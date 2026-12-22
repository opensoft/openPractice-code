"""Bound openChart adapter. No client-selected endpoint, operator or peer credentials."""
from time import monotonic
from uuid import uuid4

from .ehr_admission import check
from .ehr_contract import EhrRefusal
from .ehr_transport import config, exchange
from .handoff_wire import LINK_PIN, PIN, STATUS, pack, unpack, validator
from .registry.ehr_link import CONTRACT, PeerAccess, RevisionRejected


def _request(cfg, action, body, *, timeout=None):
    nonce = uuid4().hex
    request = {"action": action, "body": body}
    try:
        packet = pack(cfg, "request", nonce, request)
        options = {"timeout": timeout} if timeout is not None else {}
        raw = exchange(cfg, nonce, "1.0", packet, handoff=True, **options)
        reply = unpack(cfg, "reply", nonce, raw)
        check(set(reply) == {"action", "body"} and reply["action"] == action)
        return nonce, reply["body"]
    except TimeoutError:
        raise
    except Exception:
        if action == "status":
            # A malformed status affects this encounter only.
            raise EhrRefusal() from None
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

    def can_create(self, patient_id):
        subject = self._config().get("handoff_subjects", {}).get(patient_id)
        return isinstance(subject, dict) and subject.get("active") is True and subject.get("create") is True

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
        if isinstance(answer, dict) and "no_write" in answer:
            expected = {"no_write": True, "link": link_id, "message": message_id}
            if answer["no_write"] is not True or answer != expected:
                raise EhrRefusal()
            raise RevisionRejected(link_id, message_id)
        return answer

    def exchange(self, message, *, if_match):
        return self._result("confirm", message["subject"]["openpractice_patient"]["value"],
                            message["link_id"], message["message_id"], sent=message, revision=if_match)

    def read_result(self, patient_id, link_id, message_id):
        return self._result("lookup", patient_id, link_id, message_id)


def peer(route):
    return ChartPeer(route)


class StatusPreview:
    """One short wait budget for the authorized, locally mapped visits on a schedule."""

    def __init__(self, practice, office):
        self.office = [practice, office]
        self.deadline = monotonic() + 3.0

    def read(self, uid, encounter, subscriber):
        if monotonic() >= self.deadline:
            return None
        try:
            cfg = config("practice")
            check(cfg.get("handoff_enabled") is True and cfg.get("handoff_office") == self.office
                  and cfg.get("documentation_status_pin") == PIN)
            item = cfg["links"][uid]
            check(item["subscriber"] == subscriber and item["billing_access"] == "active"
                  and encounter in item["encounters"])
            body = dict(contract=STATUS, contract_version="1.0", tenant=cfg["tenant"], practice=cfg["practice"],
                        chart=cfg["chart"], patient=item["patient"], link=uid, encounter=encounter)
            remaining = self.deadline - monotonic()
            if remaining < 0.05:
                return None
            timeout = (remaining / 3, remaining * 2 / 3)
            nonce, answer = _request(cfg, "status", dict(body, pin=PIN), timeout=timeout)
            if validator().is_valid(answer) and answer == dict(body, request=nonce, status=answer["status"]):
                return answer["status"]
        except TimeoutError:
            # A slow peer must not impose a fresh wait for every remaining row.
            self.deadline = 0.0
        except Exception:
            return None
        return None
