"""
Resource cleanup: a channel must not leave anything behind on D-Bus when it stops.

Every ShellyChannel opens its own D-Bus connection (ShellyChannel.create), and the
localsettings client is created on that same connection. Stopping the channel closes
the aiovelib Service, which unexports the objects and releases the well-known name --
but a released name is not a closed connection. These tests count the connections on
the private bus, so a connection that outlives its channel shows up as a leak.

Channels are stopped on every disable, on every role change (the channel is restarted
so the service type can change) and whenever a device is torn down, so anything leaked
here accumulates for the lifetime of the driver process.
"""
import pytest

from shelly_stack import make_stack, service_name

DISABLE_CYCLE = "aabbccdd5001"
ROLE_CYCLE = "aabbccdd5002"
TWO_CHANNEL = "aabbccdd5003"
FAULT_START = "aabbccdd5004"

ONE_SWITCH = ["--switch-channels", "1"]
TWO_SWITCHES = ["--switch-channels", "2"]
EM1_ONLY = ["--switch-channels", "0", "--em1-channels", "1"]

# How many enable/disable cycles to run. One cycle is enough to show a leak; several
# make it unambiguous that it accumulates rather than being a one-off offset.
CYCLES = 4


def setup(s):
	s.add_mock("disable-cycle", DISABLE_CYCLE, *ONE_SWITCH)
	s.add_mock("role-cycle", ROLE_CYCLE, *EM1_ONLY)
	s.add_mock("two-channel", TWO_CHANNEL, *TWO_SWITCHES)
	s.add_mock("fault-start", FAULT_START, *ONE_SWITCH)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
	yield from make_stack(tmp_path_factory, "leaks", setup, preseed_ips=True)


def _enable(stack, serial, index=1):
	stack.set_enabled(serial, index, 1)


def _disable(stack, serial, index=1):
	stack.set_enabled(serial, index, 0)


def test_channel_disable_releases_its_dbus_connection(stack):
	""" One enable/disable cycle must return the bus to the state it started in. """
	stack.wait_for(lambda: stack.device(DISABLE_CYCLE, "Reachable") == 1, "device reachable")
	before = stack.client.connection_count()

	_enable(stack, DISABLE_CYCLE)
	name = service_name("acload", DISABLE_CYCLE)
	stack.wait_service(name)
	with_channel = stack.client.connection_count()
	assert with_channel > before, "enabling a channel should open at least one connection"

	_disable(stack, DISABLE_CYCLE)
	stack.wait_service_gone(name)
	# The name is gone; the connection must be gone too.
	stack.wait_for(lambda: stack.client.connection_count() == before,
		f"connection count back to {before} (was {with_channel} with the channel up)")


def test_repeated_enable_disable_does_not_accumulate_connections(stack):
	""" The actual regression guard: N cycles must not cost N connections. """
	stack.wait_for(lambda: stack.device(DISABLE_CYCLE, "Reachable") == 1, "device reachable")
	name = service_name("acload", DISABLE_CYCLE)
	baseline = stack.client.connection_count()

	for _ in range(CYCLES):
		_enable(stack, DISABLE_CYCLE)
		stack.wait_service(name)
		_disable(stack, DISABLE_CYCLE)
		stack.wait_service_gone(name)

	stack.wait_for(lambda: stack.client.connection_count() == baseline,
		f"connection count back to {baseline} after {CYCLES} enable/disable cycles")


def test_role_change_does_not_leak(stack):
	""" A role change restarts the channel to swap the service type, so it stops a
	    channel without the user disabling anything. """
	_enable(stack, ROLE_CYCLE)
	acload = service_name("acload", ROLE_CYCLE)
	genset = service_name("genset", ROLE_CYCLE)
	stack.wait_service(acload)
	baseline = stack.client.connection_count()

	for target, old in ((genset, acload), (acload, genset)):
		role = target.split(".")[2]
		assert stack.client.set_value(old, "/Role", "s", role) == 0
		stack.wait_service_gone(old)
		stack.wait_service(target)

	stack.wait_for(lambda: stack.client.connection_count() == baseline,
		f"connection count back to {baseline} after two role changes")


def test_sibling_channel_survives_a_channel_stop(stack):
	""" Guards the assumption the fix relies on: each channel owns its own connection,
	    so disconnecting one must not disturb another. """
	for index in (1, 2):
		_enable(stack, TWO_CHANNEL, index)
	names = [service_name("acload", TWO_CHANNEL, i) for i in (0, 1)]
	for name in names:
		stack.wait_service(name)

	_disable(stack, TWO_CHANNEL, 1)
	stack.wait_service_gone(names[0])

	# The surviving channel must still answer reads and writes.
	assert stack.client.get_value(names[1], "/Connected") == 1
	assert stack.client.set_value(names[1], "/SwitchableOutput/1/State", "i", 1) == 0
	stack.wait_for(lambda: stack.mocks["two-channel"].rpc("Switch.GetStatus", id=1)["output"] is True,
		"sibling channel still switches")


def test_failed_channel_start_releases_its_connection(stack):
	""" The "failed channel start being retried" case: create() opens the connection,
	    then the handler's ainit() fails (here forced by faulting Switch.GetStatus), so
	    the channel is torn down before its service is ever registered. That connection
	    must still be released -- and because failed starts are retried, a leak here
	    would cost one connection per attempt, not a one-off. """
	stack.wait_for(lambda: stack.device(FAULT_START, "Reachable") == 1, "device reachable")
	name = service_name("acload", FAULT_START)
	mock = stack.mocks["fault-start"]
	mock.rpc("Mock.SetFaults", methods=["Switch.GetStatus"])
	baseline = stack.client.connection_count()
	attempts = lambda: sum(1 for _, m in mock.rpc("Mock.GetCallLog") if m == "Switch.GetStatus")
	try:
		# Each fresh enable triggers a start that fails; no attempt may outlive its
		# connection. Without the release this count climbs by one per failed start.
		for _ in range(CYCLES):
			mock.rpc("Mock.GetCallLog", reset=True)
			_enable(stack, FAULT_START)
			stack.wait_for(lambda: attempts() >= 1, "the channel start was attempted")
			assert not stack.client.has_name(name), "a channel whose init fails must not register a service"
			stack.wait_for(lambda: stack.client.connection_count() == baseline,
				f"failed start released its connection (back to {baseline})")
			_disable(stack, FAULT_START)
	finally:
		mock.rpc("Mock.SetFaults", methods=[])
	# With the fault cleared the channel comes up -- proving the fault was the only thing
	# stopping it and nothing was left broken -- and tearing it down still leaks nothing.
	_enable(stack, FAULT_START)
	stack.wait_service(name)
	_disable(stack, FAULT_START)
	stack.wait_service_gone(name)
	stack.wait_for(lambda: stack.client.connection_count() == baseline,
		f"back to baseline {baseline} after recovery and disable")
