// SPDX-License-Identifier: Apache-2.0
#ifndef MJOLNIR_ATTEST_H
#define MJOLNIR_ATTEST_H

#include <stddef.h>

struct json_object;

/* PCRs covered by the signed UKI, ascending; shared with the quote emitter. */
extern const int mjolnir_pcr_indices[];
extern const size_t mjolnir_pcr_count;

/* Returns a json-c object describing the boot state. Caller owns the result. */
struct json_object *mjolnir_attestation(void);

/* Adds a "quote" built from a TPM2_Quote over the attested PCRs. No-op when
 * the provisioned AK cannot be used; the verifier then fails closed. */
void mjolnir_add_tpm_quote(struct json_object *root);

#endif
