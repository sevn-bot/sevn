"""System tool requests use named managers and owner-defined policy floors."""

import pytest

pytestmark = pytest.mark.xfail(reason="green after W4", strict=False)


@pytest.mark.parametrize("packages", [[], ["-r"], ["a;b"], ["../outside"], ["a b"], ["p"] * 21])
def test_invalid_packages_never_start_a_manager(packages):
    from sevn.domain.errors import DomainError
    from sevn.tools.system import package_command

    with pytest.raises(DomainError, match="package") as error:
        package_command("apt", packages)
    assert error.value.code == "invalid_params"


@pytest.mark.parametrize(
    ("manager", "flag"),
    [
        ("brew", "install"),
        ("pip", "--user"),
        ("uv", "tool"),
        ("npm", "--prefix"),
        ("flatpak", "--user"),
        ("cargo", "install"),
    ],
)
def test_user_package_command(manager, flag):
    from sevn.tools.system import package_command

    argv = package_command(manager, ["example"])
    assert argv[0] == manager and flag in argv and argv[-1] == "example"
    assert "sudo" not in argv


@pytest.mark.parametrize(
    ("level", "field", "risk", "policy", "expected"),
    [
        ("full", "never", "high", "auto", "deny"),
        ("standard", "ask", "medium", "auto", "ask"),
        ("full", "allow", "high", "ask", "ask"),
    ],
)
def test_action_floor(level, field, risk, policy, expected):
    from sevn.control.profile import action_decision

    assert action_decision(level=level, permission=field, risk=risk, bot_policy=policy) == expected


@pytest.mark.parametrize(("platform", "manager"), [("darwin", "launchctl"), ("linux", "systemctl")])
def test_user_service_targets_only_the_user_manager(platform, manager):
    from sevn.tools.system import service_command

    argv = service_command(
        platform=platform, action="restart", name="example.service", system=False
    )
    assert argv[0] == manager
    assert any(arg == "--user" or arg.startswith("gui/") for arg in argv)
