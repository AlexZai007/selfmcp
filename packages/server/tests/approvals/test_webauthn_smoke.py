"""py_webauthn + Chromium's virtual authenticator, end to end, with the approval challenge
of ``contracts.approvals`` as the WebAuthn challenge (ADR 0040). This is the reference the
real ``auth/passkeys.py`` and the approve page are built against; it needs no server.
"""

import json

import pytest

from selfmcp_core.contracts.approvals import ApprovalTarget, challenge_digest
from selfmcp_core.testing.browser import passkey_page, require_browser

pytestmark = [pytest.mark.m3, pytest.mark.approvals, pytest.mark.browser,
              pytest.mark.timeout(120)]
ORIGIN = "http://localhost:8765"
RP_ID = "localhost"


async def test_registration_then_approval_assertion_with_user_verification():
    await require_browser()
    import webauthn
    from webauthn.helpers import exceptions, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    async with passkey_page(ORIGIN + "/", html="<!doctype html><title>t</title>") as auth:
        reg = webauthn.generate_registration_options(
            rp_id=RP_ID, rp_name="SelfMCP test", user_name="owner",
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED))
        created = await auth.create(json.loads(options_to_json(reg)))
        registered = webauthn.verify_registration_response(
            credential=created, expected_challenge=reg.challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, require_user_verification=True)
        assert len(await auth.credentials()) == 1

        def request(target: ApprovalTarget, nonce: bytes):
            challenge = challenge_digest("draft.approve", target, nonce)
            opts = webauthn.generate_authentication_options(
                rp_id=RP_ID, challenge=challenge,
                allow_credentials=[PublicKeyCredentialDescriptor(id=registered.credential_id)],
                user_verification=UserVerificationRequirement.REQUIRED)
            return challenge, json.loads(options_to_json(opts))

        def verify(assertion, challenge, sign_count):
            return webauthn.verify_authentication_response(
                credential=assertion, expected_challenge=challenge, expected_rp_id=RP_ID,
                expected_origin=ORIGIN,
                credential_public_key=registered.credential_public_key,
                credential_current_sign_count=sign_count, require_user_verification=True)

        nonce = bytes(range(32))
        challenge, options = request(ApprovalTarget("d_1"), nonce)
        assertion = await auth.get(options)
        ok = verify(assertion, challenge, registered.sign_count)
        assert ok.user_verified and ok.new_sign_count > registered.sign_count

        # the same assertion does not approve another draft, origin or counter state
        other, _ = request(ApprovalTarget("d_2"), nonce)
        with pytest.raises(exceptions.InvalidAuthenticationResponse):
            verify(assertion, other, registered.sign_count)
        with pytest.raises(exceptions.InvalidAuthenticationResponse):
            verify(assertion, challenge, ok.new_sign_count)  # replay: counter did not grow
        with pytest.raises(exceptions.InvalidAuthenticationResponse):
            webauthn.verify_authentication_response(
                credential=assertion, expected_challenge=challenge, expected_rp_id=RP_ID,
                expected_origin="http://localhost:9999",
                credential_public_key=registered.credential_public_key,
                credential_current_sign_count=registered.sign_count,
                require_user_verification=True)

        # Touched, but the user was not verified. Chromium refuses when the page requires
        # verification; a page that discourages it (what a tampered page would ask for)
        # gets an assertion, and the server side must reject that one.
        await auth.set_user_verified(False)
        challenge2, options2 = request(ApprovalTarget("d_1"), bytes(32))
        with pytest.raises(Exception, match="NotAllowedError"):
            await auth.get(options2)
        unverified = await auth.get({**options2, "userVerification": "discouraged"})
        with pytest.raises(exceptions.InvalidAuthenticationResponse):
            verify(unverified, challenge2, ok.new_sign_count)
