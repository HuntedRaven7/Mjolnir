// SPDX-License-Identifier: Apache-2.0
// TPM2_Quote emission for the compiled Mjolnir attestation helper.
//
// The attestation key is provisioned off-node into a TPM persistent handle,
// and its public key is delivered as the mjolnir.ak-public.pem credential
// (see docs/PROVISIONING.md). Nothing is generated or stored in the image and
// no shell or interpreter is used. On any failure no "quote" is published, so
// the verifier cannot mark the report verified.

#define _GNU_SOURCE
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <json-c/json.h>
#include <openssl/evp.h>

#include <tss2/tss2_sys.h>
#include <tss2/tss2_tctildr.h>

#include "attest.h"

/* Persistent AK handle and public credential created by provisioning. */
#define MJOLNIR_AK_HANDLE ((TPMI_DH_OBJECT)0x81000002)
#define MJOLNIR_AK_PUBLIC "/run/credentials/@system/mjolnir.ak-public.pem"


static void quote_error(const char *what, TSS2_RC rc) {
    fprintf(stderr, "mjolnir-fleet: TPM2 quote unavailable: %s (0x%08x)\n",
            what, (unsigned)rc);
}

static char *read_ak_public(void) {
    FILE *f = fopen(MJOLNIR_AK_PUBLIC, "rb");
    if (!f) return NULL;
    char *buf = calloc(1, 4096);
    if (!buf) {
        fclose(f);
        return NULL;
    }
    size_t n = fread(buf, 1, 4095, f);
    fclose(f);
    if (n == 0 || strncmp(buf, "-----BEGIN PUBLIC KEY-----",
                          strlen("-----BEGIN PUBLIC KEY-----")) != 0) {
        free(buf);
        return NULL;
    }
    return buf;
}

static char *b64_encode(const unsigned char *in, size_t len) {
    if (len == 0 || len > INT_MAX) return NULL;
    char *out = calloc(1, 4 * ((len + 2) / 3) + 1);
    if (!out) return NULL;
    EVP_EncodeBlock((unsigned char *)out, in, (int)len);
    return out;
}

void mjolnir_add_tpm_quote(struct json_object *root) {
    struct json_object *ts_obj = NULL;
    const char *timestamp = "";
    if (json_object_object_get_ex(root, "timestamp", &ts_obj) &&
        json_object_get_type(ts_obj) == json_type_string)
        timestamp = json_object_get_string(ts_obj);
    if (!timestamp || !*timestamp || strlen(timestamp) > 64) {
        quote_error("timestamp", 0);
        return;
    }
    char *pem = read_ak_public();
    if (!pem) {
        quote_error("AK public credential", 0);
        return;
    }

    TSS2_TCTI_CONTEXT *tcti = NULL;
    TSS2_SYS_CONTEXT *sys = NULL;
    int sys_ready = 0;
    const char *tcti_name = access("/dev/tpmrm0", F_OK) == 0
                                ? "device:/dev/tpmrm0" : "device:/dev/tpm0";
    TSS2_RC rc = Tss2_TctiLdr_Initialize(tcti_name, &tcti);
    if (rc != TSS2_RC_SUCCESS) {
        quote_error("TCTI init", rc);
        goto done_pem;
    }

    size_t sys_size = Tss2_Sys_GetContextSize(0);
    sys = calloc(1, sys_size);
    if (!sys) goto done;
    rc = Tss2_Sys_Initialize(sys, sys_size, tcti, NULL);
    if (rc != TSS2_RC_SUCCESS) {
        quote_error("SAPI init", rc);
        goto done;
    }
    sys_ready = 1;

    TPM2B_PUBLIC pub;
    TPM2B_NAME name, qualified_name;
    memset(&pub, 0, sizeof(pub));
    memset(&name, 0, sizeof(name));
    memset(&qualified_name, 0, sizeof(qualified_name));
    rc = Tss2_Sys_ReadPublic(sys, MJOLNIR_AK_HANDLE, NULL, &pub, &name,
                             &qualified_name, NULL);
    if (rc != TSS2_RC_SUCCESS) {
        quote_error("ReadPublic", rc);
        goto done;
    }

    TPMT_SIG_SCHEME scheme = {0};
    scheme.scheme = pub.publicArea.parameters.rsaDetail.scheme.scheme;
    if (scheme.scheme != TPM2_ALG_RSASSA && scheme.scheme != TPM2_ALG_RSAPSS) {
        quote_error("AK signature scheme", 0);
        goto done;
    }
    scheme.details.rsassa.hashAlg = TPM2_ALG_SHA256;

    TPML_PCR_SELECTION sel = {0};
    sel.count = 1;
    sel.pcrSelections[0].hash = TPM2_ALG_SHA256;
    sel.pcrSelections[0].sizeofSelect = 2;
    for (size_t i = 0; i < mjolnir_pcr_count; i++) {
        int pcr = mjolnir_pcr_indices[i];
        if (pcr < 0 || pcr >= 16) continue;
        sel.pcrSelections[0].pcrSelect[pcr / 8] |= (BYTE)(1u << (pcr % 8));
    }

    /* extraData is the reported timestamp, so freshness is signed too. */
    TPM2B_DATA qualifying = {0};
    qualifying.size = (UINT16)strlen(timestamp);
    memcpy(qualifying.buffer, timestamp, qualifying.size);

    TPM2B_ATTEST quoted;
    TPMT_SIGNATURE signature;
    memset(&quoted, 0, sizeof(quoted));
    memset(&signature, 0, sizeof(signature));
    rc = Tss2_Sys_Quote(sys, MJOLNIR_AK_HANDLE, NULL, &qualifying, &scheme,
                        &sel, &quoted, &signature, NULL);
    if (rc != TSS2_RC_SUCCESS) {
        quote_error("Quote", rc);
        goto done;
    }

    /* Both RSASSA and RSAPSS carry a TPM2B_PUBLIC_KEY_RSA signature buffer. */
    const TPM2B_PUBLIC_KEY_RSA *sig = NULL;
    if (signature.sigAlg == TPM2_ALG_RSASSA)
        sig = &signature.signature.rsassa.sig;
    else if (signature.sigAlg == TPM2_ALG_RSAPSS)
        sig = &signature.signature.rsapss.sig;
    if (!sig || sig->size == 0) {
        quote_error("signature", 0);
        goto done;
    }

    char *nonce_b64 = b64_encode(qualifying.buffer, qualifying.size);
    char *att_b64 = b64_encode(quoted.attestationData, quoted.size);
    char *sig_b64 = b64_encode(sig->buffer, sig->size);
    if (!nonce_b64 || !att_b64 || !sig_b64) {
        quote_error("encoding", 0);
        free(nonce_b64);
        free(att_b64);
        free(sig_b64);
        goto done;
    }

    struct json_object *quote = json_object_new_object();
    json_object_object_add(quote, "akPublicKeyPem", json_object_new_string(pem));
    json_object_object_add(quote, "attestationBase64",
                           json_object_new_string(att_b64));
    json_object_object_add(quote, "signatureBase64",
                           json_object_new_string(sig_b64));
    json_object_object_add(root, "nonce", json_object_new_string(nonce_b64));
    json_object_object_add(root, "quote", quote);

    free(nonce_b64);
    free(att_b64);
    free(sig_b64);

done:
    if (sys_ready) Tss2_Sys_Finalize(sys);
    free(sys);
    Tss2_TctiLdr_Finalize(&tcti);
done_pem:
    free(pem);
}
