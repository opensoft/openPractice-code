"""EB-10 refusal reasons on the signed site endpoints, before payload processing."""

from base64 import b64encode
from hmac import digest
from importlib.util import find_spec, module_from_spec
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from open_practice.ehr_admission import pair_id, verify
from open_practice.ehr_transport import channel, decode_wire
from open_practice.ehr_wire import CONTRACT, Refused, encode, validator


class SiteVersionTests(TestCase):
    def setUp(self):
        self.link = str(uuid4())
        self.cfg = {
            "role": "practice", "tenant": "SYN", "chart": "chart", "practice": "practice",
            "local_site": "practice.localhost", "peer_site": "chart.localhost",
            "operators": {"synthetic-operator": "SYN-OPERATOR"}, "integration_user": "synthetic-peer", "transport_key": "ab" * 32,
            "links": {self.link: {"patient": "SYN-P", "subscriber": "SYN-S", "billing_access": "active"}},
        }
        self.session = SimpleNamespace(user="synthetic-peer")
        frappe = SimpleNamespace(
            conf={"ehr_exchange": self.cfg}, local=SimpleNamespace(site="practice.localhost"),
            session=self.session, db=SimpleNamespace(sql=Mock(return_value=[])), whitelist=lambda **kwargs: lambda fn: fn,
        )
        self.enterContext(patch.dict("sys.modules", {
            "frappe": frappe, "frappe.utils.password": SimpleNamespace(decrypt=Mock(), encrypt=Mock()),
        }))
        self.links = self.controller("open_practice.ehr_links")
        self.facts = self.controller("open_practice.ehr_site")
        self.facts.locked = Mock()

    @staticmethod
    def controller(name):
        # Import each controller against this test site without caching the fake site.
        spec = find_spec(name)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        module.decode_wire = Mock(side_effect=AssertionError("payload reached"))
        return module

    def refused(self, controller, version, reason):
        with self.subTest(contract=controller.__name__, version=version):
            with self.assertRaises(Refused) as exc:
                controller.receive(self.link, version, "unused")
            self.assertEqual(str(exc.exception), reason)
            controller.decode_wire.assert_not_called()

    def test_distinguish_major_minor_and_malformed_versions(self):
        self.refused(self.links, "2.0", "unsupported_major_version")
        self.refused(self.facts, "2.1", "schema_invalid")
        for controller in (self.links, self.facts):
            for marker in ("0.1", "3.0", "197.9"):
                self.refused(controller, marker, "unsupported_major_version")
            for marker in ("1.1", "1", "03.0", "3.01", "3.0\n", "٣.0", None, [], {}, False):
                self.refused(controller, marker, "schema_invalid")

        self.facts.locked.assert_not_called()

    def test_unbound_links_fail_before_accessing_the_ledger(self):
        for invalid in ([], {}, None, str(uuid4())):
            self.link = invalid
            for controller in (self.links, self.facts):
                for marker in ("1.0", "3.0"):
                    self.refused(controller, marker, "binding_required")
        self.facts.locked.assert_not_called()

    def test_supported_versions_continue_to_payload_authentication(self):
        for controller, version in ((self.links, "1.0"), (self.facts, "1.0"), (self.facts, "2.0")):
            with self.subTest(contract=controller.__name__, version=version):
                with self.assertRaisesRegex(AssertionError, "payload reached"):
                    controller.receive(self.link, version, "unused")
                controller.decode_wire.assert_called_once_with("unused")
                controller.decode_wire.reset_mock()
        self.facts.locked.assert_not_called()

    def test_unauthorized_sender_fails_before_version_classification(self):
        for user in ("Guest", "synthetic-operator", "synthetic-other"):
            self.session.user = user
            for controller in (self.links, self.facts):
                with self.subTest(user=user):
                    self.refused(controller, "3.0", "not_authorized")
        self.facts.locked.assert_not_called()

    def check_packet(self, controller, version, packet):
        with patch.object(controller, "decode_wire", decode_wire):
            with self.assertRaisesRegex(Refused, "^schema_invalid$"):
                controller.receive(self.link, version, b64encode(packet).decode("ascii"))
        self.facts.locked.assert_not_called()

    def revoke_packet(self):
        self.cfg.update(patient_link_pin=self.links.PIN, link_key="cd" * 32)
        msg = self.links._message(
            self.cfg, self.link, "link.revoked",
            {"reason": "peer_request", "revoked_by": "SYN-OPERATOR"}, str(uuid4()),
        )
        msg["issuer"] = self.cfg["chart"]
        return self.links._pack(self.cfg, self.link, msg)

    def test_unbound_packets_never_reach_ledger_or_json_decoder(self):
        packet = self.revoke_packet()
        for version in ("1.0", "2.0"):
            channel(self.cfg, self.link, version)  # Warm canonical schema validators only.
        body = packet.partition(b"\n")[2]
        with patch.object(self.links, "json", autospec=True) as parser:
            for bad in (body, b"\n" + body, b"0" * 64 + b"\n" + body):
                self.check_packet(self.links, "1.0", bad)
            parser.loads.assert_not_called()
        for version in ("1.0", "2.0"):
            for bad in (body, b"\n" + body, packet):
                with self.subTest(version=version), patch("open_practice.ehr_wire.json.loads") as loads:
                    self.check_packet(self.facts, version, bad)
                    loads.assert_not_called()

    def test_link_pin_and_canonical_bytes_required(self):
        packet = self.revoke_packet()
        self.cfg.pop("patient_link_pin")
        self.check_packet(self.links, "1.0", packet)
        self.cfg["patient_link_pin"] = "0" * 64
        self.check_packet(self.links, "1.0", packet)
        self.cfg["patient_link_pin"] = self.links.PIN
        for content in (b"{}", FileNotFoundError()):
            with self.subTest(content=content), patch("pathlib.Path.read_bytes", side_effect=[content]):
                self.links.schema.cache_clear()
                self.check_packet(self.links, "1.0", packet)

    def test_clinical_schema_required_before_lock(self):
        self.addCleanup(validator.cache_clear)
        for version in ("1.0", "2.0"):
            peer = channel(self.cfg, self.link, version)
            packet = peer.pack("notify", self.clinical_message(peer))
            for content in (b"{}", FileNotFoundError()):
                with self.subTest(version=version, content=content):
                    validator.cache_clear()
                    with patch("pathlib.Path.read_bytes", side_effect=[content]):
                        with self.assertRaisesRegex(Refused, "^schema_invalid$"):
                            self.facts.receive(self.link, version, b64encode(packet).decode("ascii"))
                    self.facts.decode_wire.assert_not_called()
                    self.facts.locked.assert_not_called()
            with (
                patch.object(self.facts, "decode_wire", decode_wire),
                patch.object(self.facts, "locked", side_effect=LookupError("admission reached")) as lock,
                self.assertRaisesRegex(LookupError, "admission reached"),
            ):
                self.facts.receive(self.link, version, b64encode(packet).decode("ascii"))
            lock.assert_called_once_with(self.cfg)

    def test_missing_or_disagreeing_clinical_pins_are_schema_failures(self):
        cfg = self.cfg
        record = {"contract": CONTRACT, "pair": pair_id(cfg)}
        for proof in ({}, None, [], {"record": None}, {"record": []}):
            with self.subTest(proof=proof), self.assertRaisesRegex(Refused, "^schema_invalid$"):
                verify(cfg, proof)
        for pins in (None, {"1.0": "0" * 64}):
            if pins is not None:
                record["pins"] = pins
            with self.subTest(pins=pins), self.assertRaisesRegex(Refused, "^schema_invalid$"):
                verify(cfg, {"record": record})

    def test_response_from_another_read_is_refused_before_observation(self):
        peer = channel(self.cfg, self.link, "2.0")
        gate = Mock()
        message = self.clinical_message(peer)
        message.update(message_type="facts.result", payload={"result": "no_billable_facts"})
        stale = peer.pack("response/" + "0" * 32, message)
        matching = peer.pack("response/" + "1" * 32, message)

        def read(exchange, encounter):
            return exchange(peer.pack("read", {"nonce": "1" * 32, "encounter": encounter}))

        with (
            patch.object(self.facts, "Receiver") as receiver,
            patch.object(self.facts, "exchange", side_effect=[stale, matching]),
            patch.object(type(peer), "validate", wraps=peer.validate) as validate,
        ):
            receiver.return_value.read.side_effect = read
            with self.assertRaisesRegex(Refused, "^schema_invalid$"):
                self.facts._read_projection("SYN-E", self.cfg, self.link, gate, peer)
            validate.assert_not_called()
            gate.observe.assert_not_called()
            self.assertEqual(self.facts._read_projection("SYN-E", self.cfg, self.link, gate, peer), matching)
            validate.assert_called_once_with(message)
            gate.observe.assert_called_once_with(message)
            gate.current.assert_called_once_with()

    def test_existing_link_body_needs_a_matching_digest_and_canonical_encoding(self):
        packet = self.revoke_packet()
        body = packet.partition(b"\n")[2]
        msg = self.links._unpack(self.cfg, self.link, packet, "link.revoked")
        self.assertEqual(packet, self.links._pack(self.cfg, self.link, msg))
        meta = ["SYN", "chart", "practice", self.link, self.links.NAME, "1.0"]
        for suffix in ([], ["0" * 64]):
            self.check_packet(self.links, "1.0", self.signed(meta + suffix, body, self.cfg["link_key"]))
        for malformed in (body + b" ", b"[]", b"{", b"\xff"):
            self.check_packet(self.links, "1.0", self.signed(meta + [self.links.PIN], malformed, self.cfg["link_key"]))

    @staticmethod
    def signed(metadata, body, key):
        tag = digest(bytes.fromhex(key), encode(metadata) + b"\n" + body, "sha256")
        return tag.hex().encode() + b"\n" + body

    def clinical_message(self, peer):
        message = {
            "contract": CONTRACT, "contract_version": peer.version, "message_type": "encounter.documentation_final",
            "link_id": self.link, "issuer": peer.chart, "subject": peer.subject, "message_id": str(uuid4()),
            "issued_at": "2026-11-20T15:00:00Z",
            "payload": {"resource_refs": [{"resource_type": "Encounter", "id": "SYN-E", "version": 1}]},
        }
        self.assertTrue(validator(peer.version).is_valid(message))
        return message

    def test_digest_binding_on_both_clinical_versions(self):
        for version in ("1.0", "2.0"):
            peer = channel(self.cfg, self.link, version)
            message = self.clinical_message(peer)
            body = encode(message)
            for selection in ([], ["0" * 64]):
                meta = [CONTRACT, version, *selection, peer.scope, "billing", "notify"]
                self.check_packet(self.facts, version, self.signed(meta, body, self.cfg["transport_key"]))
            verified = peer.unpack("notify", peer.pack("notify", message))
            self.assertEqual(verified, message)

    def test_omitted_wire_is_a_controlled_refusal(self):
        for controller in (self.facts, self.links):
            with self.subTest(controller=controller.__name__), patch.object(controller, "decode_wire", decode_wire):
                with self.assertRaisesRegex(Refused, "^schema_invalid$"):
                    controller.receive(self.link, "1.0")
        self.facts.locked.assert_not_called()
