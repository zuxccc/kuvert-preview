"""Native User Profile configuration only. Never enumerate/update/delete user records."""

import copy


def username_profile(profile):
    result = copy.deepcopy(profile)
    for attribute in result["attributes"]:
        if attribute["name"] in {"email", "firstName", "lastName"}:
            attribute.pop("required", None)
    if not any(a["name"] == "username" for a in result["attributes"]):
        raise RuntimeError("Native username attribute missing; refusing profile replacement")
    return result


def configure(request, token):
    base = "/admin/realms/email-messenger-dev"
    previous = request(base + "/users/profile", token=token)
    desired = username_profile(previous)
    request(base + "/users/profile", desired, token, method="PUT")
    request(
        base,
        {"registrationEmailAsUsername": False, "loginWithEmailAllowed": True, "editUsernameAllowed": False},
        token,
        method="PUT",
    )
    actual = request(base + "/users/profile", token=token)
    if any(
        a.get("required") for a in actual["attributes"] if a["name"] in {"email", "firstName", "lastName"}
    ):
        raise RuntimeError("Native optional profile fields not applied")
    print(
        "Username registration enabled; optional email/name. Existing users, credentials and IDs were not updated."
    )
