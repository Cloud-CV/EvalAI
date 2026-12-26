"""Exercise the real HTTPS endpoints with a trust root scoped to this process."""

import requests

SITE = "https://web.evalai.test"
STAFF = "https://staff.evalai.test"


def call(client, path, status=200, **options):
    response = client.request(
        options.pop("method", "GET"),
        path,
        verify="/run/qa-public.pem",
        timeout=12,
        allow_redirects=False,
        **options,
    )
    if response.status_code != status:
        raise RuntimeError(
            f"{path} returned {response.status_code}. Expected {status}."
        )
    return response


def require(passed, label):
    if not passed:
        raise RuntimeError(f"HTTPS check failed for {label}.")


def run():
    client = requests.Session()
    client.trust_env = False
    landing = call(client, SITE + "/")
    require(
        "script-src 'self'" in landing.headers["Content-Security-Policy"],
        "script policy",
    )
    require(
        "max-age=" in landing.headers["Strict-Transport-Security"],
        "strict transport security",
    )
    require(
        landing.headers["X-Content-Type-Options"] == "nosniff", "content type"
    )
    client.headers.update({"X-EvalAI-Request": "web", "Origin": SITE})
    auth = call(
        client,
        SITE + "/api/auth/login/",
        method="POST",
        json={"username": "explorer", "password": "password"},
    )
    require(auth.json() == {"signedIn": True}, "sign-in")
    cookie = auth.headers["Set-Cookie"]
    require(cookie.startswith("__Host-evalai="), "host cookie")
    require(
        all(
            field in cookie
            for field in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/")
        ),
        "secure cookie attributes",
    )
    require(
        call(client, SITE + "/api/auth/session/").json()["username"]
        == "explorer",
        "signed-in session",
    )
    call(client, SITE + "/api/auth/logout/", method="POST")
    require(call(client, SITE + "/api/auth/session/").json() is None, "logout")
    staff = requests.Session()
    staff.trust_env = False
    call(staff, STAFF + "/api/admin/login/")
    require(
        any(
            cookie.secure and cookie.name == "evalai_local_csrf"
            for cookie in staff.cookies
        ),
        "staff cookie",
    )
    call(staff, STAFF + "/api/next/index/", 404)
    print(
        "TLS checks passed for both hosts, secure cookies, login, session, logout, CSP, HSTS and staff isolation."
    )


if __name__ == "__main__":
    run()
