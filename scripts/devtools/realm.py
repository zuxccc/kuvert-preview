"""Native Keycloak configuration, not an authentication implementation. No seeded users/OTP."""

import json


def realm_definition(origin, client_secret, observer_secret):
    def ex(name, n, config=None):
        r = dict(authenticator=name, requirement="REQUIRED", priority=n, authenticatorFlow=False)
        if config:
            r["authenticatorConfig"] = config
        return r

    def sub(alias, n, requirement="CONDITIONAL"):
        return dict(flowAlias=alias, priority=n, requirement=requirement, authenticatorFlow=True)

    def flow(alias, executions, top=False):
        return dict(
            alias=alias,
            providerId="basic-flow",
            topLevel=top,
            builtIn=False,
            authenticationExecutions=executions,
        )

    def client(identifier, secret, **kwargs):
        return dict(
            clientId=identifier,
            secret=secret,
            enabled=True,
            publicClient=False,
            directAccessGrantsEnabled=False,
            **kwargs,
        )

    mapper = dict(
        name="execution-derived-amr",
        protocol="openid-connect",
        protocolMapper="oidc-amr-mapper",
        config={"id.token.claim": "true", "access.token.claim": "true"},
    )
    return dict(
        realm="email-messenger-dev",
        enabled=True,
        displayName="Email Messenger",
        sslRequired="all",
        registrationAllowed=True,
        registrationEmailAsUsername=False,
        loginWithEmailAllowed=True,
        duplicateEmailsAllowed=False,
        editUsernameAllowed=False,
        resetPasswordAllowed=True,
        verifyEmail=False,
        rememberMe=True,
        internationalizationEnabled=True,
        supportedLocales=["ru", "en"],
        defaultLocale="ru",
        loginTheme="email-messenger",
        accountTheme="keycloak.v3",
        bruteForceProtected=True,
        permanentLockout=False,
        failureFactor=5,
        waitIncrementSeconds=60,
        maxFailureWaitSeconds=900,
        maxDeltaTimeSeconds=3600,
        passwordPolicy="length(12) and upperCase(1) and lowerCase(1) and digits(1) and notUsername and notEmail",
        otpPolicyType="totp",
        otpPolicyAlgorithm="HmacSHA1",
        otpPolicyDigits=6,
        otpPolicyPeriod=30,
        browserFlow="em-browser",
        attributes={"acr.loa.map": json.dumps({"basic": 1, "mfa": 2})},
        ssoSessionIdleTimeout=1800,
        ssoSessionMaxLifespan=2592000,
        ssoSessionIdleTimeoutRememberMe=2592000,
        ssoSessionMaxLifespanRememberMe=2592000,
        clientSessionIdleTimeout=0,
        clientSessionMaxLifespan=0,
        accessTokenLifespan=300,
        revokeRefreshToken=True,
        refreshTokenMaxReuse=0,
        authenticationFlows=[
            flow(
                "em-browser",
                [
                    dict(
                        authenticator="auth-cookie",
                        requirement="ALTERNATIVE",
                        priority=0,
                        authenticatorFlow=False,
                    ),
                    sub("em-auth", 10, "ALTERNATIVE"),
                ],
                True,
            ),
            flow("em-auth", [sub("em-password", 10), sub("em-mfa", 20)]),
            flow(
                "em-password",
                [
                    ex("conditional-level-of-authentication", 10, "loa1"),
                    ex("auth-username-password-form", 20, "pwd-ref"),
                ],
            ),
            flow(
                "em-mfa",
                [
                    ex("conditional-level-of-authentication", 10, "loa2"),
                    sub("em-second-factor", 20, "REQUIRED"),
                ],
            ),
            flow(
                "em-second-factor",
                [
                    dict(ex("auth-otp-form", 10, "otp-ref"), requirement="ALTERNATIVE"),
                    dict(ex("auth-recovery-authn-code-form", 20, "recovery-ref"), requirement="ALTERNATIVE"),
                ],
            ),
        ],
        authenticatorConfig=[
            dict(alias="loa1", config={"loa-condition-level": "1", "loa-max-age": "36000"}),
            dict(alias="loa2", config={"loa-condition-level": "2", "loa-max-age": "0"}),
            *[
                dict(alias=a, config={"default.reference.value": v, "default.reference.maxAge": "600"})
                for a, v in [("pwd-ref", "pwd"), ("otp-ref", "otp"), ("recovery-ref", "recovery-code")]
            ],
        ],
        clients=[
            client(
                "email-messenger-web",
                client_secret,
                standardFlowEnabled=True,
                redirectUris=[origin + "/auth/callback"],
                webOrigins=[origin],
                protocolMappers=[
                    mapper,
                    dict(
                        name="bff-resource-audience",
                        protocol="openid-connect",
                        protocolMapper="oidc-audience-mapper",
                        config={
                            "included.custom.audience": "email-messenger-web",
                            "access.token.claim": "true",
                            "id.token.claim": "false",
                        },
                    ),
                ],
                attributes={
                    "pkce.code.challenge.method": "S256",
                    "default.acr.values": "mfa",
                    "backchannel.logout.url": origin + "/auth/backchannel-logout",
                    "backchannel.logout.session.required": "true",
                    "backchannel.logout.revoke.offline.tokens": "true",
                },
            ),
            client(
                "email-messenger-session-observer",
                observer_secret,
                standardFlowEnabled=False,
                serviceAccountsEnabled=True,
                optionalClientScopes=["kc-admin-api"],
            ),
        ],
        users=[],
    )
