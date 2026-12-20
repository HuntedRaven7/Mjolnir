#!/usr/bin/env python3
"""Check that the shipped claims bind to local PVs on the encrypted state mount."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORAGE = ROOT / "files/manifests/storage"
KUBESTELLAR = ROOT / "files/manifests/kubestellar"
CLASS = "mjolnir-local"
# The pinned Alpine image creates its postgres user with UID and GID 70.
POSTGRES_UID = "70"
POSTGRES_GID = "70"
POSTGRES_DIGEST = "sha256:c7526c0f6c3f30260a563d7bcf8ad778effac59a44f8ffa86678c35418338609"
STORAGE_TMPFILES = ROOT / "files/config/tmpfiles.d/mjolnir-storage.conf"
NODE_PLACEHOLDER = "${HOMELAB_STORAGE_NODE}"
# Documented default in include/versions.yml: the image's default hostname.
STORAGE_NODE_DEFAULT = "mjolnir"
CONTROL_PLANE_TOLERATIONS = {
    "node-role.kubernetes.io/control-plane": ("Exists", "NoSchedule"),
    "node-role.kubernetes.io/master": ("Exists", "NoSchedule"),
}


def documents(path: Path) -> list[str]:
    return [part for part in re.split(r"(?m)^---\s*$", path.read_text()) if part.strip()]


def kind(doc: str) -> str:
    match = re.search(r"(?m)^kind:\s*(\S+)", doc)
    return match.group(1) if match else ""


def scalar(doc: str, key: str) -> str | None:
    match = re.search(rf"(?m)^\s*{re.escape(key)}:\s*(.*?)\s*$", doc)
    if not match:
        return None
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value or None


def name(doc: str) -> str | None:
    match = re.search(r"(?ms)^metadata:\n(?P<body>(?:[ \t]+.*\n)+)", doc)
    return scalar(match.group("body"), "name") if match else None


def access_modes(doc: str) -> set[str]:
    inline = re.search(r"(?m)^\s*accessModes:\s*\[([^\]]*)\]", doc)
    if inline:
        return set(re.findall(r"\w+", inline.group(1)))
    block = re.search(r"(?ms)^\s*accessModes:\s*\n(?P<body>(?:\s*-\s*\S.*\n)+)", doc)
    return set(re.findall(r"(?m)^\s*-\s*(\S+)", block.group("body"))) if block else set()


def gib(text: str | None) -> float | None:
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*Gi\b", text or "")
    return float(match.group(1)) if match else None


def console_ids() -> tuple[str, str]:
    text = "\n".join(documents(KUBESTELLAR / "10-kubestellar-console.yaml"))
    user = re.search(r"(?m)^\s+runAsUser:\s*(\d+)\s*$", text)
    group = re.search(r"(?m)^\s+runAsGroup:\s*(\d+)\s*$", text)
    if not user or not group:
        return "", ""
    return user.group(1), group.group(1)


def claims() -> list[dict]:
    found = []
    for doc in documents(KUBESTELLAR / "10-kubestellar-console.yaml"):
        if kind(doc) == "PersistentVolumeClaim":
            found.append({"label": "Console PVC", "name": name(doc), "spec": doc,
                          "mount": doc, "template": False})
    for doc in documents(KUBESTELLAR / "20-postgres.yaml"):
        if kind(doc) == "StatefulSet" and "volumeClaimTemplates:" in doc:
            block = doc.split("volumeClaimTemplates:", 1)[1]
            match = re.search(r"(?m)^\s+name:\s*(\S+)", block)
            found.append({"label": "Postgres data claim", "name": match.group(1),
                          "spec": block, "mount": doc, "template": True})
    return found


def volumes() -> list[dict]:
    found = []
    for path in sorted(STORAGE.glob("*.yaml")):
        for doc in documents(path):
            if kind(doc) != "PersistentVolume":
                continue
            capacity = re.search(r"(?ms)^  capacity:\s*\n(?P<body>(?:    .*\n)+)", doc)
            host_path = re.search(r"(?ms)^  hostPath:\s*\n(?P<body>(?:    .*\n)+)", doc)
            host = host_path.group("body") if host_path else ""
            found.append({"name": name(doc), "class": scalar(doc, "storageClassName"),
                          "size": gib(capacity.group("body")) if capacity else None,
                          "modes": access_modes(doc), "path": scalar(host, "path"),
                          "type": scalar(host, "type"),
                          "reclaim": scalar(doc, "persistentVolumeReclaimPolicy"),
                          "doc": doc})
    return found


def template_spec(doc: str) -> str:
    template = re.search(r"(?m)^  template:[ \t]*\n(?P<body>(?:[ \t]+.*\n|[ \t]*\n)*)", doc)
    if not template:
        return ""
    spec = re.search(r"(?m)^    spec:[ \t]*\n(?P<body>(?:[ \t]+.*\n|[ \t]*\n)*)",
                     template.group("body"))
    return spec.group("body") if spec else ""


def pod_templates() -> list[tuple[str, str]]:
    found = []
    for filename in ("10-kubestellar-console.yaml", "20-postgres.yaml",
                     "10-kubestellar-full.yaml"):
        for doc in documents(KUBESTELLAR / filename):
            if kind(doc) in ("Deployment", "StatefulSet", "Job") and \
                    re.search(r"(?m)^  template:\s*$", doc):
                found.append((f"{filename} {kind(doc)} {name(doc)}", doc))
    return found


def tolerations(spec: str) -> dict[str, tuple[str, str]]:
    block = re.search(r"(?m)^      tolerations:[ \t]*\n(?P<body>(?:[ \t]+.*\n|[ \t]*\n)*)", spec)
    if not block:
        return {}
    found = {}
    for entry in re.split(r"(?m)^      - ", block.group("body"))[1:]:
        key = scalar(entry, "key")
        if key:
            found[key] = (scalar(entry, "operator") or "", scalar(entry, "effect") or "")
    return found


def pinned_to_node(doc: str) -> bool:
    block = re.search(r"(?m)^  nodeAffinity:[ \t]*\n(?P<body>(?:[ \t]+.*\n|[ \t]*\n)*)", doc)
    if not block or "requiredDuringSchedulingIgnoredDuringExecution" not in block.group("body"):
        return False
    return bool(re.search(
        r"(?m)^[ \t]+- key:[ \t]*kubernetes\.io/hostname[ \t]*\n"
        r"[ \t]+operator:[ \t]*In[ \t]*\n"
        r"[ \t]+values:[ \t]*\n"
        r"[ \t]+-[ \t]+" + re.escape(NODE_PLACEHOLDER) + r"[ \t]*$",
        block.group("body")))


def main() -> int:
    errors: list[str] = []

    storage_docs = [doc for path in sorted(STORAGE.glob("*.yaml")) for doc in documents(path)]
    classes = [doc for doc in storage_docs if kind(doc) == "StorageClass"]
    if len(classes) != 1:
        errors.append(f"storage manifests: expected one StorageClass, found {len(classes)}")
    else:
        sc = classes[0]
        if name(sc) != CLASS:
            errors.append(f"StorageClass: name is {name(sc)!r}, expected {CLASS!r}")
        if scalar(sc, "provisioner") != "kubernetes.io/no-provisioner":
            errors.append("StorageClass: provisioner is not kubernetes.io/no-provisioner")
        if "storageclass.kubernetes.io/is-default-class" in sc:
            errors.append("StorageClass: a default class would add a class to the Postgres claim")

    mount = (ROOT / "files/config/systemd/var-lib-mjolnir.mount").read_text()
    state = re.search(r"(?m)^Where=(\S+)", mount)
    state_path = state.group(1) if state else ""
    if not state_path or state_path not in (ROOT / "docs/IMPERMANENCE.md").read_text():
        errors.append("state mount: /var/lib/mjolnir is not the documented MjolnirState path")

    pvs = volumes()
    seen_paths: set[str] = set()
    for pv in pvs:
        label = f"PV {pv['name']}"
        pv_class = pv["class"] or ""
        if pv_class not in (CLASS, ""):
            errors.append(f"{label}: storageClassName is {pv['class']!r}")
        if pv["reclaim"] != "Retain":
            errors.append(f"{label}: reclaim policy is {pv['reclaim']!r}")
        if pv["type"] != "DirectoryOrCreate":
            errors.append(f"{label}: hostPath type is {pv['type']!r}")
        if not pv["path"] or not pv["path"].startswith(state_path + "/"):
            errors.append(f"{label}: path {pv['path']!r} is outside the state mount")
        elif pv["path"] in seen_paths:
            errors.append(f"{label}: duplicate host path {pv['path']}")
        seen_paths.add(pv["path"])
        if pv["size"] is None or pv["size"] <= 0:
            errors.append(f"{label}: missing capacity")
        if not pinned_to_node(pv["doc"]):
            errors.append(f"{label}: nodeAffinity does not pin the PV to {NODE_PLACEHOLDER}")

    for label, doc in pod_templates():
        found = tolerations(template_spec(doc))
        for key, expected in CONTROL_PLANE_TOLERATIONS.items():
            if found.get(key) != expected:
                errors.append(f"{label}: missing toleration {key}:{expected[1]}")
    if not any((pv["class"] or "") == "" for pv in pvs):
        errors.append("storage manifests: no empty-class PV for the unmodified Postgres claim")

    for path in sorted(ROOT.glob("files/manifests/**/*.yaml")):
        for doc in documents(path):
            if kind(doc) != "StatefulSet" or "volumeClaimTemplates:" not in doc:
                continue
            block = doc.split("volumeClaimTemplates:", 1)[1]
            if re.search(r"(?m)^\s*storageClassName\s*:", block):
                errors.append(
                    f"{path.relative_to(ROOT)}: StatefulSet template sets storageClassName")

    conf = STORAGE_TMPFILES.read_text() if STORAGE_TMPFILES.is_file() else ""
    if not conf:
        errors.append(f"{STORAGE_TMPFILES.relative_to(ROOT)}: missing")
    rules: dict[str, tuple[str, str, str]] = {}
    for line in conf.splitlines():
        rule = re.match(r"^d\s+(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+-", line)
        if rule:
            rules[rule.group(1)] = (rule.group(2), rule.group(3), rule.group(4))
    if state_path and state_path + "/kubernetes" not in rules:
        errors.append("tmpfiles: no rule for the storage parent directory")
    uid, gid = console_ids()
    if not uid or not gid:
        errors.append("Console Deployment: runAsUser or runAsGroup missing")
    if POSTGRES_DIGEST not in (KUBESTELLAR / "20-postgres.yaml").read_text():
        errors.append("Postgres image digest changed; recheck the tmpfiles owner")
    for pv in pvs:
        expected = (POSTGRES_UID, POSTGRES_GID) if (pv["class"] or "") == "" else (uid, gid)
        actual = rules.get(pv["path"] or "")
        if actual is None:
            errors.append(f"PV {pv['name']}: no tmpfiles rule for {pv['path']}")
        elif actual != ("0700", expected[0], expected[1]):
            errors.append(f"PV {pv['name']}: tmpfiles rule {actual} != 0700/{expected[0]}/{expected[1]}")
    config_bst = (ROOT / "elements/config/files.bst").read_text()
    if ("/config/tmpfiles.d/mjolnir-storage.conf" not in config_bst
            or "${root}/usr/lib/tmpfiles.d/mjolnir-storage.conf" not in config_bst):
        errors.append("elements/config/files.bst: storage tmpfiles config is not installed")

    all_manifests = "\n".join(doc for path in sorted(KUBESTELLAR.glob("*.yaml"))
                              for doc in documents(path))
    unmatched = list(pvs)
    found_claims = claims()
    if not found_claims:
        errors.append("no Console PVC or Postgres volumeClaimTemplate found")
    for claim in found_claims:
        label = claim["label"]
        claim_class = scalar(claim["spec"], "storageClassName") or ""
        expected_class = "" if claim["template"] else CLASS
        if claim_class != expected_class:
            errors.append(f"{label}: class {claim_class!r}, expected {expected_class!r}")
        size = gib(scalar(claim["spec"], "storage"))
        modes = access_modes(claim["spec"])
        if size is None or not modes:
            errors.append(f"{label}: missing storage request or access modes")
            continue
        candidates = [pv for pv in unmatched if (pv["class"] or "") == claim_class
                      and pv["size"] is not None and pv["size"] >= size
                      and modes <= pv["modes"]]
        if not candidates:
            errors.append(f"{label}: no unbound PV supplies {size}Gi with {sorted(modes)}")
            continue
        unmatched.remove(min(candidates, key=lambda pv: pv["size"]))
        reference = (f"claimName: {claim['name']}" if not claim["template"]
                     else re.search(r"(?m)^\s*- name:\s*" + re.escape(claim["name"]) + r"\s*$",
                                    claim["mount"]))
        if not reference:
            errors.append(f"{label}: no workload volume uses {claim['name']!r}")
        if not claim["template"] and f"claimName: {claim['name']}" not in all_manifests:
            errors.append(f"{label}: claim is not referenced by any shipped workload")

    bst = (ROOT / "elements/k8s/manifests.bst").read_text()
    target = 'cp /manifests/storage/*.yaml "${root}/usr/share/mjolnir/manifests/kubestellar/"'
    if target not in bst:
        errors.append("elements/k8s/manifests.bst: storage manifests are not installed")
    mapping = f"s/{NODE_PLACEHOLDER}/%{{homelab-storage-node}}/g"
    if mapping not in bst:
        errors.append("elements/k8s/manifests.bst: no substitution for the storage node placeholder")
    if "kubestellar/00-local-storage.yaml" not in bst:
        errors.append("elements/k8s/manifests.bst: storage PV manifest is not substituted")
    versions = (ROOT / "include/versions.yml").read_text()
    if not re.search(r"(?m)^[ \t]+homelab-storage-node:[ \t]*[\"']?"
                     + re.escape(STORAGE_NODE_DEFAULT) + r"[\"']?[ \t]*$", versions):
        errors.append("include/versions.yml: no default for homelab-storage-node")
    if re.search(r"(?m)^[ \t]+homelab-storage-node:", bst):
        errors.append("elements/k8s/manifests.bst: storage node default must come from versions.yml")
    rendered = (STORAGE / "00-local-storage.yaml").read_text().replace(
        NODE_PLACEHOLDER, STORAGE_NODE_DEFAULT)
    if "${HOMELAB_" in rendered or not re.search(
            r"(?m)^[ \t]+-[ \t]+" + re.escape(STORAGE_NODE_DEFAULT) + r"[ \t]*$", rendered):
        errors.append("storage manifests: node placeholder substitution is incomplete")
    apply = (ROOT / "src/mjolnir.c").read_text()
    dirs = re.search(r"const char \*dirs\[\] = \{(?P<body>.*?)\};", apply, re.DOTALL)
    if not dirs or 'MANIFEST_DIR "/kubestellar"' not in dirs.group("body"):
        errors.append("mjolnir-apply: kubestellar directory is not applied")
    if not list(STORAGE.glob("*.yaml")):
        errors.append("storage manifests: no files to install")

    if errors:
        print("Storage manifest checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Storage manifest checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
