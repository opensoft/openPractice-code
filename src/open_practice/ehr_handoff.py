"""Bound openChart adapter. No client-selected endpoint, operator or peer credentials."""
from uuid import uuid4

from .ehr_admission import check
from .ehr_contract import EhrRefusal
from .ehr_transport import config, exchange, link_for
from .handoff_wire import LINK_PIN, PIN, STATUS, pack, unpack, validator
from .registry.ehr_link import CONTRACT, PeerAccess, RevisionRejected


def _request(cfg, action, body):
    nonce = uuid4().hex
    request = {"action": action, "body": body}
    try:
        packet = pack(cfg, "request", nonce, request)
        raw = exchange(cfg, nonce, "1.0", packet, handoff=True)
        reply = unpack(cfg, "reply", nonce, raw)
        check(set(reply) == {"action", "body"} and reply["action"] == action)
        return nonce, reply["body"]
    except Exception:
        # No transport error proves a definite outcome.
        raise TimeoutError() from None


class ChartPeer:
    def __init__(self, route):
        self.route = route
        self._config()

    def _config(self):
        cfg = config("practice")
        if (cfg.get("handoff_enabled") is not True or cfg.get("patient_link_pin") != LINK_PIN
                or cfg["practice"] != self.route.practice_issuer or cfg["chart"] != self.route.ehr_issuer
                or cfg.get("handoff_office") != [self.route.practice_id, self.route.office_id]):
            raise EhrRefusal()
        return cfg

    def access(self, patient_id):
        self._config()
        return PeerAccess(self.route, patient_id, "patient_link", "integration", CONTRACT, "1.0", LINK_PIN)

    def _send(self, action, patient, **fields):
        cfg = self._config()
        body = dict(fields, patient=patient, office=cfg["handoff_office"])
        return _request(cfg, action, body)[1]

    def demographics(self, patient_id, target):
        return self._send("compare", patient_id, target=target, link=None)

    def linked_demographics(self, patient_id, link_id, target):
        return self._send("compare", patient_id, target=target, link=link_id)

    def _result(self, action, patient, link_id, message_id, **fields):
        answer = self._send(action, patient, link=link_id, message=message_id, **fields)
        if answer == {"no_write": True, "link": link_id, "message": message_id}:
            raise RevisionRejected(link_id, message_id)
        return answer

    def exchange(self, message, *, if_match):
        return self._result("confirm", message["subject"]["openpractice_patient"]["value"],
                            message["link_id"], message["message_id"], sent=message, revision=if_match)

    def read_result(self, patient_id, link_id, message_id):
        return self._result("lookup", patient_id, link_id, message_id)


def peer(route):
    return ChartPeer(route)


def unsigned(encounter, subscriber):
    """Only positive evidence can change the existing neutral hold."""
    try:
        cfg = config("practice")
        check(cfg.get("documentation_status_pin") == PIN)
        uid = link_for(cfg, encounter)
        item = cfg["links"][uid]
        check(item["subscriber"] == subscriber and item["billing_access"] == "active")
        from .ehr_admission import pair_id
        import frappe
        check(not frappe.db.sql("SELECT 1 FROM ehr_revoked WHERE pair=%s AND uid=%s", (pair_id(cfg), uid)))
        body = dict(contract=STATUS, contract_version="1.0", tenant=cfg["tenant"], practice=cfg["practice"],
                    chart=cfg["chart"], patient=item["patient"], link=uid, encounter=encounter)
        nonce, answer = _request(cfg, "status", dict(body, pin=PIN))
        return validator().is_valid(answer) and answer == dict(body, request=nonce, status="unsigned")
    except Exception:
        return False
