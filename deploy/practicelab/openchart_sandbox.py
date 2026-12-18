"""OpenPractice integration test. Only a pod-local OpenChart QA provider is accepted."""
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4
from open_practice.clinical_facts import Receiver
from open_practice.ehr_wire import Channel, CONTRACT, PINS

REQUEST = Path(__file__).with_name("openchart-sandbox.json")


def post(route, packet, port=8500):
    conn = HTTPConnection("127.0.0.1", port, timeout=175 if route == "/create" else 20)
    try:
        conn.request("POST", route, packet, {"Content-Type": "application/octet-stream"})
        response = conn.getresponse()
        return response.status, response.read(1_049_000)
    finally:
        conn.close()


def require(condition, stage):
    if not condition:
        raise RuntimeError(stage)


def run(run_id, transport=post):
    request = json.loads(REQUEST.read_text(encoding="utf8"))
    require(request == dict(application="openchart", fixture="completed-office-visit", contract=CONTRACT,
                            version="2.0", teardown="always"), "fixture contract")
    run_id = str(UUID(run_id))
    version = request["version"]
    body = dict(run=run_id, fixture=request["fixture"], version=version, pin=PINS[version])
    status, raw = transport("/create", json.dumps(body).encode())
    require(status == 201, "create")
    lease = json.loads(raw)
    try:
        require(lease["run"] == run_id and lease["pin"] == PINS[version] and lease["version"] == version
                and lease["apps"] == ["frappe", "open_chart"] and lease["database"].startswith("11.8."), "baseline")
        peer = lease["peer"]
        require(peer["tenant"] == "SYN-" + run_id and peer["subscriber"] == "SYN-SUBSCRIBER"
                and peer["chart"] == "openchart-test" and peer["practice"] == "openpractice-test", "patient link")
        channel = Channel(**peer, version=version, pin=PINS[version],
                          key=bytes.fromhex(lease["key"]), authorize=lambda: "active")

        def exchange(packet):
            status, response = transport("/billing", packet)
            require(status == 200, "signed exchange")
            return response

        with TemporaryDirectory() as tmp:
            receiver = Receiver(channel, Path(tmp) / "receiver.sqlite")
            require(receiver.read(exchange) is True, "capability")
            facts = receiver.read(exchange, lease["encounter"])
            require(facts and facts.subscriber_ref == "SYN-SUBSCRIBER"
                    and facts.service_date.isoformat() == "2026-11-20"
                    and facts.diagnoses == ("E11.9", "I10") and facts.revision, "billing facts")
            require(receiver.read(exchange, "SYN-OTHER-VISIT") is None, "unrelated encounter")
            other = replace(channel, link=str(uuid4()))
            packet = dict(nonce=uuid4().hex, encounter=lease["encounter"])
            require(transport("/billing", other.pack("read", packet))[0] == 403, "unrelated patient link")
            stale = channel.pack("read", packet)
    finally:
        status, response = transport("/release", json.dumps({"releaseToken": lease["releaseToken"]}).encode())
        proof = json.loads(response)
        expected = {"databaseRemoved", "databaseUserRemoved", "siteDirectoryRemoved"}
        require(status == 200 and isinstance(proof, dict) and proof.keys() == expected
                and all(value is True for value in proof.values()), "release")
    require(transport("/billing", stale)[0] == 410, "post-release read")
    return dict(run=run_id, fixture=request["fixture"], version=version, created=True, capability=True,
                apps=lease["apps"], databaseVersion=lease["database"],
                serviceDate=facts.service_date.isoformat(), diagnoses=list(facts.diagnoses),
                otherEncounterEmpty=True, otherLinkDenied=True, afterReleaseGone=True, **proof)
