"""Generate fresh identity fixtures in memory for an isolated test realm."""
import base64
import hashlib
import json
import secrets
import uuid

IMAGE="sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3"


def make():
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(value):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])

    def certificate(public_key, subject, ca):
        builder = (x509.CertificateBuilder()
                   .subject_name(name(subject)).issuer_name(name(authority))
                   .public_key(public_key).serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(minutes=3))
                   .not_valid_after(now + datetime.timedelta(hours=1))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
                   .add_extension(x509.KeyUsage(
                       digital_signature=True, content_commitment=False, key_encipherment=not ca,
                       data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                       encipher_only=False, decipher_only=False), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                       root.public_key()), critical=False))
        if not ca:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(subject)]), critical=False)
            builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        return builder.sign(root, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    authority = "Disposable openPractice clinician QA authority"
    now = datetime.datetime.now(datetime.timezone.utc)
    root = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_cert = certificate(root.public_key(), authority, True)
    idp_cert = certificate(key.public_key(), "identity.test", False)
    public=key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
    cfg=dict(issuer="https://identity.test:8443/realms/clinicians",provider="clinician@registry.test",
             password=secrets.token_urlsafe(28)+"1Aa!",subject=str(uuid.uuid4()),registrar_secret=secrets.token_hex(32),
             practice_secret=secrets.token_hex(32),spki=base64.b64encode(hashlib.sha256(public).digest()).decode())
    realm=dict(realm="clinicians",enabled=True,registrationAllowed=False,resetPasswordAllowed=False,
        clients=[
            dict(clientId="practice-qa",enabled=True,protocol="openid-connect",publicClient=False,
                 clientAuthenticatorType="client-secret",secret=cfg["practice_secret"],standardFlowEnabled=True,
                 attributes={"pkce.code.challenge.method":"S256"},directAccessGrantsEnabled=False,
                 redirectUris=["http://practice-qa.localhost:18245/api/method/open_practice.frappe_keycloak.callback"]),
            dict(clientId="qa-chart-registrar",enabled=True,protocol="openid-connect",serviceAccountsEnabled=True,
                 clientAuthenticatorType="client-secret",publicClient=False,standardFlowEnabled=False,
                 directAccessGrantsEnabled=False,secret=cfg["registrar_secret"])],
        users=[
            dict(id=cfg["subject"],username=cfg["provider"],email=cfg["provider"],emailVerified=True,
                 enabled=True,firstName="Synthetic",lastName="Clinician",
                 credentials=[dict(type="password",value=cfg["password"],temporary=False)]),
            dict(username="service-account-qa-chart-registrar",enabled=True,serviceAccountClientId="qa-chart-registrar",
                 clientRoles={"realm-management":["create-client"]})])
    app={"qa-oidc.json":json.dumps(cfg).encode(),"qa-idp-ca.pem":ca_cert}
    idp={"opt/keycloak/data/import/clinicians-realm.json":json.dumps(realm).encode(),
         "run/qa-tls/tls.crt":idp_cert,
         "run/qa-tls/tls.key":key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption())}
    return app,idp


def launch(d,run,label,blob):
    cid=d("run","--pull","never","--name",run+"-identity","--label",label,"--network",run,
          "--network-alias","identity.test","-d","--tmpfs","/opt/keycloak/data/import:uid=1000,mode=0700",
          "--tmpfs","/run/qa-tls:uid=1000,mode=0700","--entrypoint","/bin/bash",IMAGE,"-ec",
          "until [ -f /run/qa-tls/ready ]; do sleep 1; done; exec /opt/keycloak/bin/kc.sh start-dev --http-enabled=false --https-certificate-file=/run/qa-tls/tls.crt --https-certificate-key-file=/run/qa-tls/tls.key --hostname=https://identity.test:8443 --import-realm")
    for filename,contents in blob.items():
        d("exec","-i","-u","1000:0",cid,"/bin/bash","-ec",
          'umask 077; cat > "$1"; test -s "$1"', "qa", "/"+filename,inp=contents)
    d("exec","-u","1000:0",cid,"/bin/bash","-ec",
      "test -s /run/qa-tls/tls.crt && test -s /run/qa-tls/tls.key && test -s /opt/keycloak/data/import/clinicians-realm.json; : > /run/qa-tls/ready")
    return cid
