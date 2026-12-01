#!/usr/bin/env python3
"""App Store Connect helpers for the signing jobs.

  load-signing-material  production: fetch the App Store Connect key from Secret Manager,
                         write it to $RUNNER_TEMP/asc (0600) and export its ids to $GITHUB_ENV.
  preflight              key accepted? app record visible? TestFlight group present and internal?
  revoke-runner-certs    revoke the signing certificates THIS runner created, so CI never
                         accumulates certificates in the team account.

Why revoke: a fresh macOS runner has an empty keychain, so automatic signing with
-allowProvisioningUpdates asks Apple for a new Apple Development certificate on every run.
Nothing removed them, and the team hit Apple's certificate limit.

A certificate is revoked only if BOTH hold:
  - its serial number is in this runner's keychain (Xcode created or imported it here), and
  - it was created during this run (Apple certificates expire exactly one year after
    creation, so its expiry is within a day of SIGN_STARTED + 365 days).
Anyone's local certificate fails the first test; a persistent certificate imported from a
secret fails the second.

Env:
  ASC_KEY_KIND       team (the default) or individual. A team key's tokens name its issuer id (iss);
                     an individual key carries its user's role and app access, has no issuer id,
                     and cannot use the Provisioning endpoints (certificates, profiles)
  ASC_KEY_ID, ASC_ISSUER_ID  App Store Connect API key id and issuer id (team keys only)
  ASC_KEY_PATH | ASC_KEY_B64 the .p8 key: a file (production) or its base64 (devnet)
  BUNDLE_ID          preflight: app bundle id (default io.pcf.polkadotapp)
  TESTFLIGHT_GROUP   preflight: group the build is for (optional)
  SIGN_STARTED       revoke-runner-certs: unix time the job started
  IOS_SIGNING_SECRET load-signing-material: projects/<p>/secrets/<s>, a YAML map with
                     key-id, issuer-id, team-id, private-key; or, for an individual key,
                     key-kind: individual, key-id, team-id, private-key and no issuer-id
  GCP_ACCESS_TOKEN   load-signing-material: token of the identity allowed to read it
"""
import base64
import binascii
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import NoReturn

import jwt
import requests
import yaml
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

API = "https://api.appstoreconnect.apple.com"
SECRET_MANAGER = "https://secretmanager.googleapis.com/v1"
HTTP_TIMEOUT = 30  # seconds; no call may hang the always() revoke step
SECRET_NAME = re.compile(r"projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+")
IDS = {
    "key-id": re.compile(r"[A-Z0-9]{10}"),
    "issuer-id": re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    "team-id": re.compile(r"[A-Z0-9]{10}"),
}
SIGNING_KEYS = {*IDS, "private-key"}
KEY_KINDS = ("team", "individual")
# Distribution material: all four together or none. Without them the lane cannot sign.
DISTRIBUTION_KEYS = {"distribution-p12", "distribution-p12-password", "profile-app", "profile-extension"}


def die(msg: str) -> NoReturn:
    print(f"::error::{msg}")
    sys.exit(1)


def _crc32c_table() -> tuple[int, ...]:
    table = []
    for n in range(256):
        c = n
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table.append(c)
    return tuple(table)


CRC32C_TABLE = _crc32c_table()


def crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli), the checksum Secret Manager returns as dataCrc32c."""
    crc = 0xFFFFFFFF
    for b in data:
        crc = CRC32C_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def private_key_pem() -> str:
    path = os.environ.get("ASC_KEY_PATH")
    if path:
        with open(path, encoding="ascii") as f:
            return f.read()
    return base64.b64decode(os.environ["ASC_KEY_B64"]).decode()


def key_kind() -> str:
    kind = os.environ.get("ASC_KEY_KIND") or "team"
    if kind not in KEY_KINDS:
        die(f"ASC_KEY_KIND must be one of {', '.join(KEY_KINDS)}")
    return kind


def session() -> requests.Session:
    now = int(time.time())
    issuer = os.environ.get("ASC_ISSUER_ID", "")
    # Apple's token rules: a team key names its issuer; an individual key names no issuer and sets
    # sub to "user". Either one alone is unambiguous, so a mismatch is refused, not guessed.
    if key_kind() == "team":
        if not issuer:
            die("ASC_ISSUER_ID is empty; a team key needs its issuer id")
        subject = {"iss": issuer}
    else:
        if issuer:
            die("ASC_ISSUER_ID is set, but an individual key has no issuer id")
        subject = {"sub": "user"}
    token = jwt.encode(
        {**subject, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"},
        private_key_pem(),
        algorithm="ES256",
        headers={"kid": os.environ["ASC_KEY_ID"], "typ": "JWT"},
    )
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {token}"
    return s


def get_all(s: requests.Session, url: str, params: dict | None = None) -> list:
    out: list = []
    while url:
        try:
            r = s.get(url, params=params, timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            die(f"GET {url} failed: {type(e).__name__}")
        params = None
        if r.status_code != 200:
            die(f"GET {url} -> {r.status_code}: {r.text[:400]}")
        try:
            body = r.json()
        except ValueError:
            die(f"GET {url} -> 200 with a non-JSON body")
        data = body.get("data")
        out.extend(data if isinstance(data, list) else [data] if data else [])
        url = (body.get("links") or {}).get("next")
    return out


def access_secret(name: str, token: str) -> tuple[str, bytes]:
    """Latest version of a Secret Manager secret: (version name, payload bytes)."""
    url = f"{SECRET_MANAGER}/{name}/versions/latest:access"
    try:
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        die(f"GET {url} failed: {type(e).__name__}")
    if r.status_code != 200:
        die(f"GET {url} -> {r.status_code}: {r.text[:400]}")
    # From here on the body carries the secret: never echo it.
    try:
        body = r.json()
        payload = body["payload"]
        data = base64.b64decode(payload["data"], validate=True)
        want = payload.get("dataCrc32c")
        want = None if want is None else int(want)
    except (ValueError, KeyError, TypeError, binascii.Error):
        die(f"{name}: unexpected Secret Manager response shape")
    if want is not None and crc32c(data) != want:
        die(f"{name}: payload CRC32C mismatch; refusing a corrupted secret")
    return str(body.get("name", name)), data


def parse_signing_material(raw: bytes) -> dict[str, str]:
    try:
        material = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        die("signing material is not valid UTF-8 YAML")
    if not isinstance(material, dict):
        die("signing material is not a YAML map")
    if not all(isinstance(v, str) for v in material.values()):
        die("every signing material value must be a string")
    kind = material.get("key-kind", "team")
    if kind not in KEY_KINDS:
        die(f"key-kind must be one of {', '.join(KEY_KINDS)}")
    # An individual key has no issuer id, so the map must not carry one: the token's form follows from it.
    required = SIGNING_KEYS - {"issuer-id"} if kind == "individual" else SIGNING_KEYS
    optional = {"key-kind"} | DISTRIBUTION_KEYS
    extra = set(material) - required
    if set(material) & required != required or extra - optional:
        keys = ", ".join(sorted(map(str, material)))
        die(f"signing material keys are [{keys}]; key-kind {kind} expects [{', '.join(sorted(required))}]"
            f" plus optionally [{', '.join(sorted(optional))}]")
    distribution = extra & DISTRIBUTION_KEYS
    if distribution and distribution != DISTRIBUTION_KEYS:
        die(f"distribution material is incomplete: missing [{', '.join(sorted(DISTRIBUTION_KEYS - distribution))}]")

    # Mask before anything else can print them; line by line, so a stray newline cannot unmask.
    for k in (*(set(IDS) & set(material)), "private-key", *(DISTRIBUTION_KEYS & set(material))):
        for line in material[k].splitlines():
            line = line.strip()
            if line and not line.startswith("-----"):
                print(f"::add-mask::{line}")

    for k in sorted(set(material) & DISTRIBUTION_KEYS):
        try:
            base64.b64decode(material[k], validate=True) if k != "distribution-p12-password" else None
        except binascii.Error:
            die(f"{k} is not base64")
    for k, pattern in IDS.items():
        if k in material and not pattern.fullmatch(material[k]):
            die(f"{k} is malformed")
    pem = material["private-key"].strip() + "\n"
    if not pem.startswith("-----BEGIN PRIVATE KEY-----"):
        die("private-key is not a PKCS#8 PEM (-----BEGIN PRIVATE KEY-----)")
    try:
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError, UnicodeEncodeError, UnsupportedAlgorithm):
        die("private-key does not load as an unencrypted private key")
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        die("private-key is not an EC P-256 key")
    return {**material, "private-key": pem, "key-kind": kind}


def write_private(directory: str, name: str, content: bytes) -> str:
    """Write 0600, refusing to follow a symlink, and return the path."""
    path = os.path.join(directory, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(content)
    return path


def profile_identity(field: str, raw: bytes) -> tuple[str, str]:
    """(Name, UUID) of a .mobileprovision, and reject anything but an App Store profile."""
    start, end = raw.find(b"<?xml"), raw.find(b"</plist>")
    if start < 0 or end < 0:
        die(f"{field}: no plist payload in the provisioning profile")
    try:
        profile = plistlib.loads(raw[start:end + len(b"</plist>")])
    except (plistlib.InvalidFileException, ValueError):
        die(f"{field}: the provisioning profile payload does not parse")
    if "ProvisionedDevices" in profile:
        die(f"{field}: has a device list, so it is not an App Store profile")
    name, uuid = profile.get("Name"), profile.get("UUID")
    if not isinstance(name, str) or not isinstance(uuid, str):
        die(f"{field}: the provisioning profile has no Name/UUID")
    return name, uuid


def load_signing_material() -> None:
    name = os.environ.get("IOS_SIGNING_SECRET", "")
    if not SECRET_NAME.fullmatch(name):
        die("IOS_SIGNING_SECRET must be projects/<project>/secrets/<secret>")
    token = os.environ.get("GCP_ACCESS_TOKEN") or die("GCP_ACCESS_TOKEN is empty")
    version, raw = access_secret(name, token)
    material = parse_signing_material(raw)

    key_dir = os.path.join(os.environ["RUNNER_TEMP"], "asc")
    os.makedirs(key_dir, mode=0o700, exist_ok=True)
    os.chmod(key_dir, 0o700)
    key_path = write_private(key_dir, f"AuthKey_{material['key-id']}.p8", material["private-key"].encode("ascii"))

    exports = {
        "ASC_KEY_KIND": material["key-kind"],
        "ASC_KEY_ID": material["key-id"],
        "TEAM_ID": material["team-id"],
        "ASC_KEY_PATH": key_path,
    }
    if material["key-kind"] == "team":
        exports["ASC_ISSUER_ID"] = material["issuer-id"]

    # Distribution material, when present: the lane signs manually from it, so xcodebuild never asks Apple's
    # portal for a certificate or a profile. Profiles go where Xcode looks for them as well as beside the key.
    if DISTRIBUTION_KEYS <= set(material):
        p12 = base64.b64decode(material["distribution-p12"])
        exports["P12_PATH"] = write_private(key_dir, "distribution.p12", p12)
        exports["P12_PASSWORD"] = material["distribution-p12-password"]
        _, certificate, _ = pkcs12.load_key_and_certificates(p12, material["distribution-p12-password"].encode())
        if certificate is None:
            die("distribution-p12 carries no certificate")
        exports["IMPORTED_CERT_SERIAL"] = f"{certificate.serial_number:X}"
        exports["SIGNING_IDENTITY"] = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        installed = os.path.expanduser("~/Library/MobileDevice/Provisioning Profiles")
        os.makedirs(installed, exist_ok=True)
        for field, var in (("profile-app", "PROFILE_APP"), ("profile-extension", "PROFILE_EXTENSION")):
            raw_profile = base64.b64decode(material[field])
            name, uuid = profile_identity(field, raw_profile)
            path = write_private(key_dir, f"{uuid}.mobileprovision", raw_profile)
            write_private(installed, f"{uuid}.mobileprovision", raw_profile)
            exports[f"{var}_NAME"] = name
            exports[f"{var}_PATH"] = path
            print(f"installed profile {name!r} ({uuid})")

    if any(c in v for v in exports.values() for c in "\r\n"):
        die("refusing to export a multi-line value to GITHUB_ENV")
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
        f.writelines(f"{k}={v}\n" for k, v in exports.items())
    print(f"exported {', '.join(sorted(exports))} to later steps")
    print(f"signing material loaded from {version}")


def individual_key_is_narrow(s: requests.Session, bundle: str) -> None:
    """An individual key is used because its user can be limited to one app and has no Provisioning
    access. Refuse to go on if the key sees another app or can list certificates: it would then reach
    more than this lane needs."""
    seen = get_all(s, f"{API}/v1/apps", {"limit": 200})
    if [a["attributes"].get("bundleId") for a in seen] != [bundle]:
        die(f"the individual key sees {len(seen)} app records; its user must have access to {bundle} only")
    try:
        r = s.get(f"{API}/v1/certificates", params={"limit": 1}, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        die(f"GET {API}/v1/certificates failed: {type(e).__name__}")
    if r.status_code not in (401, 403):
        die(f"GET {API}/v1/certificates -> {r.status_code}: the individual key reaches the Provisioning endpoints")
    print(f"individual key: sees only {bundle}; the certificate list refused it ({r.status_code})")


def preflight() -> None:
    s = session()
    bundle = os.environ.get("BUNDLE_ID") or "io.pcf.polkadotapp"
    # filter[bundleId] also returns apps whose bundle id merely contains it: match exactly.
    found = get_all(s, f"{API}/v1/apps", {"filter[bundleId]": bundle, "limit": 200})
    apps = [a for a in found if a["attributes"].get("bundleId") == bundle]
    if len(apps) != 1:
        seen = ", ".join(sorted(str(a["attributes"].get("bundleId")) for a in found)) or "none"
        die(f"key accepted, but {len(apps)} app records match {bundle} exactly (returned: {seen})")
    app_id = apps[0]["id"]
    print(f"key accepted; app record {bundle} = {app_id}")
    if key_kind() == "individual":
        individual_key_is_narrow(s, bundle)

    groups = get_all(s, f"{API}/v1/apps/{app_id}/betaGroups", {"limit": 200})
    for g in groups:
        a = g["attributes"]
        print(f"  group {a['name']!r}: internal={a.get('isInternalGroup')} all_builds={a.get('hasAccessToAllBuilds')}")
    want = os.environ.get("TESTFLIGHT_GROUP")
    if not want:
        return
    match = [g["attributes"] for g in groups if g["attributes"]["name"] == want]
    if not match:
        die(f"TestFlight group {want!r} not found on {bundle}")
    if not match[0].get("isInternalGroup"):
        die(f"{want!r} is an EXTERNAL group; this lane distributes to internal groups only")
    if match[0].get("hasAccessToAllBuilds"):
        print(f"::warning::{want!r} receives ALL builds automatically, other lanes' builds included")


def expand(value, settings: dict[str, str]):
    """Expand $(SETTING) the way xcodebuild does, recursively, in strings and lists."""
    if isinstance(value, list):
        return [expand(v, settings) for v in value]
    if not isinstance(value, str):
        return value
    for _ in range(5):
        expanded = re.sub(r"\$[({](\w+)[)}]", lambda m: settings.get(m.group(1), ""), value)
        if expanded == value:
            return value
        value = expanded
    return value


def covers(granted, wanted) -> bool:
    """Does a profile's grant cover what a target asks for? Apple grants wildcards (7SUDX74VMC.*)."""
    if isinstance(granted, list):
        return any(covers(g, wanted) for g in granted)
    if isinstance(granted, bool) or isinstance(wanted, bool):
        return granted == wanted
    granted, wanted = str(granted), str(wanted)
    if granted.endswith("*"):
        return wanted.startswith(granted[:-1])
    return granted == wanted


def verify_signing() -> None:
    """Prove this runner can sign before anything expensive: the certificate is live at Apple (team keys
    only), the profiles embed that certificate, and every entitlement the targets ask for is granted."""
    serial = int(os.environ["IMPORTED_CERT_SERIAL"], 16)
    if key_kind() == "team":
        s = session()
        live = [c for c in get_all(s, f"{API}/v1/certificates", {"limit": 200})
                if int(c["attributes"].get("serialNumber") or "0", 16) == serial]
        if not live:
            die(f"the imported certificate (serial {serial:X}) is not listed at Apple: revoked, or from another team")
        a = live[0]["attributes"]
        print(f"certificate {a['certificateType']} {a.get('displayName')!r} is live, expires {a['expirationDate'][:10]}")
    else:
        # The certificate list is a Provisioning endpoint, which individual keys cannot use.
        print(f"certificate {serial:X}: not checked at Apple (an individual key has no Provisioning access)")

    settings = dict(line.split(" = ", 1) for line in
                    os.environ.get("BUILD_SETTINGS", "").splitlines() if " = " in line)
    # Xcode injects these at signing time from the profile's team prefix; they are not build settings.
    for key in ("AppIdentifierPrefix", "TeamIdentifierPrefix"):
        settings.setdefault(key, f"{os.environ['TEAM_ID']}.")
    fail = False
    for var, entitlements_path in (("PROFILE_APP", os.environ["APP_ENTITLEMENTS"]),
                                   ("PROFILE_EXTENSION", os.environ["EXTENSION_ENTITLEMENTS"])):
        with open(os.environ[f"{var}_PATH"], "rb") as f:
            raw = f.read()
        start, end = raw.find(b"<?xml"), raw.find(b"</plist>")
        profile = plistlib.loads(raw[start:end + len(b"</plist>")])
        granted = profile["Entitlements"]
        name = profile["Name"]
        if serial not in {x509.load_der_x509_certificate(d).serial_number
                          for d in profile.get("DeveloperCertificates", [])}:
            die(f"profile {name!r} does not embed the certificate this job signs with; regenerate it")
        expires = datetime.fromisoformat(profile["ExpirationDate"].isoformat()) \
            if hasattr(profile["ExpirationDate"], "isoformat") else None
        print(f"profile {name!r} embeds the signing certificate" + (f", expires {expires:%Y-%m-%d}" if expires else ""))

        with open(entitlements_path, "rb") as f:
            wanted = plistlib.load(f)
        for key, value in wanted.items():
            if key.startswith(("com.apple.security.app-sandbox", "com.apple.security.files")):
                continue  # macOS keys: inert on iOS and never present in a profile
            want = expand(value, settings)
            have = granted.get(key)
            if have is None:
                print(f"::error::{name}: entitlement {key} is not granted by the profile (wants {want!r})")
                fail = True
                continue
            missing = [v for v in (want if isinstance(want, list) else [want]) if not covers(have, v)]
            if missing:
                print(f"::error::{name}: {key} wants {missing}, profile grants {have!r}")
                fail = True

    if fail:
        die("the signing material does not satisfy the targets' entitlements")
    print("signing material verified: profiles match the certificate, entitlements granted")


def check_distribution() -> None:
    """After an upload: the build is there, internal testers have it, and nothing is in beta review."""
    bundle = os.environ.get("BUNDLE_ID") or "io.pcf.polkadotapp"
    number, version = os.environ["BUILD_NUMBER"], os.environ.get("MARKETING_VERSION")
    s = session()
    apps = [a for a in get_all(s, f"{API}/v1/apps", {"filter[bundleId]": bundle, "limit": 200})
            if a["attributes"].get("bundleId") == bundle]
    if not apps:
        die(f"no app record for {bundle}")
    builds = [b for b in get_all(s, f"{API}/v1/builds", {"filter[app]": apps[0]["id"], "limit": 20,
                                                         "sort": "-uploadedDate"})
              if b["attributes"].get("version") == number]
    if not builds:
        die(f"build {number} is not on the app record after the upload")
    build = builds[0]
    detail = get_all(s, f"{API}/v1/builds/{build['id']}/buildBetaDetail")
    attrs = detail[0].get("attributes", {}) if detail else {}
    external = attrs.get("externalBuildState")
    print(f"build {number} ({version or '?'}) is {build['attributes'].get('processingState')}, "
          f"internal: {attrs.get('internalBuildState')}, external: {external}")
    # READY_FOR_BETA_SUBMISSION means "could be submitted", which is the expected resting state:
    # only an actual submission is a defect here.
    if external in ("WAITING_FOR_BETA_REVIEW", "IN_BETA_REVIEW"):
        die(f"build {number} is in Beta App Review ({external}); this lane must never submit for review")
    if attrs.get("internalBuildState") != "IN_BETA_TESTING":
        die(f"build {number} is not in internal testing ({attrs.get('internalBuildState')})")
    print("upload confirmed: in internal testing, not submitted for beta review")


def runner_serials() -> set[int]:
    pem = subprocess.run(["security", "find-certificate", "-a", "-p"],
                         capture_output=True, text=True).stdout
    serials = set()
    for block in pem.split("-----END CERTIFICATE-----"):
        if "-----BEGIN CERTIFICATE-----" not in block:
            continue
        try:
            cert = x509.load_pem_x509_certificate((block + "-----END CERTIFICATE-----").encode())
        except ValueError:
            continue
        serials.add(cert.serial_number)
    return serials


def revoke_runner_certs() -> None:
    """Revoke the DEVELOPMENT certificates automatic signing created on this runner.

    Only development types, and never the certificate this job imported: a stored distribution
    certificate is in the keychain too, and a freshly issued one expires a year out like a
    created-this-run one, so the date guard alone would revoke the material we sign with.
    """
    started = datetime.fromtimestamp(int(os.environ["SIGN_STARTED"]), timezone.utc)
    earliest, latest = started + timedelta(days=364), datetime.now(timezone.utc) + timedelta(days=366)
    imported = {int(v, 16) for v in (os.environ.get("IMPORTED_CERT_SERIAL"),) if v}
    local = runner_serials() - imported
    s = session()
    revoked = 0
    for c in get_all(s, f"{API}/v1/certificates", {"limit": 200}):
        a = c["attributes"]
        try:
            serial = int(a.get("serialNumber") or "", 16)
            expires = datetime.fromisoformat(a["expirationDate"].replace("Z", "+00:00"))
        except (ValueError, KeyError, AttributeError):
            continue
        if "DEVELOPMENT" not in (a.get("certificateType") or ""):
            continue
        if serial not in local or not (earliest <= expires <= latest):
            continue
        try:
            r = s.delete(f"{API}/v1/certificates/{c['id']}", timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            die(f"revoking {a.get('certificateType')} {a.get('name')!r} ({c['id']}) failed: {type(e).__name__}")
        if r.status_code not in (204, 404):
            die(f"revoking {a.get('certificateType')} {a.get('name')!r} ({c['id']}) -> {r.status_code}: {r.text[:300]}")
        print(f"revoked {a.get('certificateType')} {a.get('name')!r} ({c['id']}), created this run")
        revoked += 1
    print(f"revoked {revoked} certificate(s) created by this runner")


if __name__ == "__main__":
    commands = {
        "load-signing-material": load_signing_material,
        "preflight": preflight,
        "verify-signing": verify_signing,
        "check-distribution": check_distribution,
        "revoke-runner-certs": revoke_runner_certs,
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        die(f"usage: asc_signing.py {{{'|'.join(commands)}}}")
    commands[sys.argv[1]]()
