import json
import unittest
from dataclasses import replace

from honorfw.api import URL, KeysRefused, Offer, Refusal, State, UpdateServer
from honorfw.http import Reply, Unanswered
from honorfw.pki import Credentials

CREDENTIALS = Credentials("the-certificate", "the-attestation", "the-id")
INSTALLED = State(
    "MTN-LGRP7-CHN 10.0.0.175", "MTN-AN80-CUST 10.0.0.157(C00)", "MTN-AN80-PRELOAD 9.0.0.1(C00R103)"
)
OFFERED = State(
    "MTN-LGRP7-CHN 11.0.0.112(SP6)",
    "MTN-AN80-CUST 11.0.0.112(C00)",
    "MTN-AN80-PRELOAD 11.0.0.1(C00R103)",
)


class FakeClient:
    def __init__(self, answer: object, status: int = 200) -> None:
        self.reply = Reply(status, {}, answer if isinstance(answer, bytes) else _json(answer))
        self.requests: list[tuple[str, dict, dict[str, str]]] = []

    def post(self, url: str, body: bytes, headers: dict[str, str]) -> Reply:
        self.requests.append((url, json.loads(body), headers))
        return self.reply


def _json(answer: object) -> bytes:
    return json.dumps(answer).encode()


def verdict(status: int, **details: object) -> dict:
    return {
        "status": status,
        "result": {
            "blVersionCheckResults": [
                {"blVersionType": 3, "status": 0},
                {"blVersionType": 1, "status": status, **details},
            ]
        },
    }


def offer(roles: tuple[int, ...] = (4, 2, 3)) -> dict:
    texts = {2: OFFERED.base, 3: OFFERED.cust, 4: OFFERED.preload}
    ids = {2: 960931, 3: 951710, 4: 929730}
    return verdict(
        0,
        blVersionInfo={"targetBlVersionNumber": "MTN-AN80 11.0.0.112(SP6C00E112R103P1)"},
        targetBlComponents=[
            {"versionPackageType": role, "versionNumber": text} for role, text in texts.items()
        ],
        updatePackages=[{"versionPackageType": role, "versionId": ids[role]} for role in roles],
    )


def ask(client: FakeClient) -> Offer | Refusal:
    return UpdateServer(client, CREDENTIALS).recovery("MTN-AN80", "all/cn", INSTALLED)


class RecoveryTest(unittest.TestCase):
    def test_offer_lists_state_and_ids_in_base_cust_preload_order(self):
        self.assertEqual(
            ask(FakeClient(offer())),
            Offer(OFFERED, (960931, 951710, 929730), "MTN-AN80 11.0.0.112(SP6C00E112R103P1)"),
        )

    def test_a_package_that_is_left_out_has_no_id(self):
        self.assertEqual(ask(FakeClient(offer(roles=(3, 2)))).ids, (960931, 951710, None))
        self.assertEqual(ask(FakeClient(offer(roles=()))).ids, (None, None, None))

    def test_an_offer_that_does_not_name_all_versions_is_partial(self):
        answer = offer()
        del answer["result"]["blVersionCheckResults"][1]["targetBlComponents"][2]
        self.assertIs(ask(FakeClient(answer)), Refusal.PARTIAL)

    def test_a_test_build_is_an_offer_like_any_other(self):
        base, build = "MTN-LGRP7-CHN 11.0.0.109(SP3log)", "MTN-AN80 11.0.0.109(SP3C00E112R103P1log)"
        answer = offer()
        system = answer["result"]["blVersionCheckResults"][1]
        system["targetBlComponents"][0]["versionNumber"] = base
        system["blVersionInfo"]["targetBlVersionNumber"] = build
        found = ask(FakeClient(answer))
        self.assertEqual((found.state, found.build), (replace(OFFERED, base=base), build))

    def test_refusals(self):
        self.assertIs(ask(FakeClient(verdict(-1))), Refusal.UNREGISTERED)
        self.assertIs(ask(FakeClient(verdict(1))), Refusal.NO_PATH)

    def test_an_error_without_a_verdict_does_not_refuse_the_state(self):
        failed_lookup = {"status": -1, "errCode": 101003404, "result": {"cotaInfo": {}}}
        for answer in (failed_lookup, {"errCode": 101003404}, {}, [], None, b"<html>", verdict(7)):
            with self.subTest(answer=answer), self.assertRaises(Unanswered):
                ask(FakeClient(answer))

    def test_an_unreadable_answer_is_not_quoted(self):
        with self.assertRaises(Unanswered) as caught:
            ask(FakeClient(b'\x80 {"deviceCertificate": "the-certificate"}'))
        self.assertNotIn("the-certificate", str(caught.exception))

    def test_other_statuses_are_no_answer(self):
        for status in (403, 429, 500):
            with self.subTest(status=status), self.assertRaises(Unanswered):
                ask(FakeClient(verdict(-1), status))

    def test_refused_credentials_are_a_definite_answer(self):
        self.assertFalse(issubclass(KeysRefused, Unanswered))
        with self.assertRaises(KeysRefused) as caught:
            ask(FakeClient(b"", 401))
        self.assertNotIn("the-", str(caught.exception))

    def test_an_offer_with_unreadable_names_is_no_answer(self):
        for role, wrong in (2, None), (2, OFFERED.cust), (3, OFFERED.preload), (4, "junk"):
            answer = offer()
            components = answer["result"]["blVersionCheckResults"][1]["targetBlComponents"]
            components[role - 2]["versionNumber"] = wrong
            with self.subTest(role=role, wrong=wrong), self.assertRaises(Unanswered):
                ask(FakeClient(answer))

    def test_an_offer_without_a_proper_build_name_is_no_answer(self):
        for name in (None, "", "MTN-AN80"):
            answer = offer()
            system = answer["result"]["blVersionCheckResults"][1]
            system["blVersionInfo"]["targetBlVersionNumber"] = name
            with self.subTest(name=name), self.assertRaises(Unanswered):
                ask(FakeClient(answer))

    def test_the_reason_names_what_the_server_said(self):
        for client, text in (
            (FakeClient({"status": -1, "errCode": 101003404}), "101003404"),
            (FakeClient(b"", 503), "503"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(Unanswered, text):
                ask(client)

    def test_question_holds_state_model_and_region(self):
        client = FakeClient(offer())
        ask(client)
        url, body, headers = client.requests[0]
        self.assertEqual(url, URL)
        self.assertEqual(set(headers), {"Content-Type", "x-requestId"})
        self.assertEqual((body["commonRules"]["plmn"], body["cotaInfo"]), ("0", {}))
        self.assertEqual(body["commonRules"]["updateAction"], "recovery")
        self.assertEqual(body["commonRules"]["devModel"], "MTN-AN80")
        self.assertEqual(body["commonRules"]["vendorCountry"], "all_cn")
        rules = body["versionPackageRules"]
        self.assertEqual(
            [(rule["versionPackageType"], rule["versionNumber"]) for rule in rules],
            [(2, INSTALLED.base), (3, INSTALLED.cust), (4, INSTALLED.preload)],
        )

    def test_credentials_travel_in_the_body_only(self):
        client = FakeClient(offer())
        ask(client)
        url, body, headers = client.requests[0]
        self.assertEqual(body["deviceInfo"], {"deviceId": "the-id"})
        self.assertEqual(body["deviceCertificate"], "the-certificate")
        self.assertEqual(body["keyAttestation"], "the-attestation")
        self.assertNotIn("the-", url + json.dumps(headers))


if __name__ == "__main__":
    unittest.main()
