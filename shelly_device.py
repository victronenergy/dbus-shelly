import aiohttp
from functools import partial

from aioshelly.common import ConnectionOptions
from aioshelly.rpc_device import RpcDevice, RpcUpdateType, WsServer
from aioshelly.exceptions import DeviceConnectionError
import asyncio
import async_timeout
try:
	from dbus_fast.aio import MessageBus
except ImportError:
	from dbus_next.aio import MessageBus

from aiovelib.localsettings import Setting
from aiovelib.service import Service, IntegerItem, TextItem
from utils import logger, wait_for_settings, formatters as fmt

import shelly_handlers

from utils import logger
from __main__ import VERSION, __file__ as processName

PRODUCT_ID_SHELLY_EM = 0xB034
PRODUCT_ID_SHELLY_SWITCH = 0xB075
PING_RETRIES = 3
CONNECTION_RETRIES = 5
background_tasks = set()

class ShellyConnectionError(Exception):
	pass

class ShellyChannel(object):
	@classmethod
	async def create(cls, bus_type, serial, channel_type_id, server, productid=0x0000, productName=None, shellyModel=None):
		bus = await MessageBus(bus_type=bus_type).connect()
		# Everything below runs on this connection. If any of it raises, create() never
		# returns, so the caller has no channel to stop() and the connection would be
		# orphaned (on every failed start, which is then retried). Drop it here and
		# re-raise, so the one success path that returns c is the only one that keeps it.
		try:
			c = cls(bus_type, bus, productid, serial, channel_type_id, server, productName, shellyModel)
			c.service = Service(bus, None)
			c.settings = await wait_for_settings(bus, itemsChanged=c.itemsChanged)

			settings_base = f'/Settings/Devices/shelly_{serial}_{c._channel_id}/'
			await c.settings.add_settings(
				Setting(settings_base + 'ClassAndVrmInstance', 'switch:50', alias=f'instance_{c._serial}_{c._channel_id}')
			)

			await c.ainit()
			return c
		except BaseException:
			bus.disconnect()
			raise

	def __init__(self, bus_type, bus, productid, serial, channel_type_id, connection, productName, shellyModel=None):
		self.service = None
		self.settings = None
		self.channel_custom_name = ""
		self._productId = productid
		self._serial = serial
		self._channel_id = int(channel_type_id.split('_')[1])
		self.bus_type = bus_type
		self.bus = bus
		self.connection = connection
		self.productName = productName
		self.shellyModel = shellyModel

	def itemsChanged(self, service, values):
		# Check if the device instance is changed
		if not f'/Settings/Devices/shelly_{self._serial}_{self._channel_id}/ClassAndVrmInstance' in values:
			return
		if f'/Settings/Devices/shelly_{self._serial}_{self._channel_id}/ClassAndVrmInstance' in values:
			try:
				instance = int(values[f'/Settings/Devices/shelly_{self._serial}_{self._channel_id}/ClassAndVrmInstance'].split(':')[-1])
				with self.service as s:
					s['/DeviceInstance'] = instance
			except:
				pass

	async def ainit(self):
		instance = int(self.settings.get_value(self.settings.alias('instance_{}_{}'.format(self._serial, self._channel_id))).split(':')[-1])

		self.service.add_item(TextItem('/Mgmt/ProcessName', processName))
		self.service.add_item(TextItem('/Mgmt/ProcessVersion', VERSION))
		self.service.add_item(TextItem('/Mgmt/Connection', self.connection))
		self.service.add_item(IntegerItem('/DeviceInstance', instance))
		self.service.add_item(IntegerItem('/ProductId', self._productId, text=fmt['productid']))
		self.service.add_item(TextItem('/ProductName', self.productName))
		self.service.add_item(IntegerItem('/Connected', 1))
		self.service.add_item(TextItem('/Serial', self._serial))
		self.service.add_item(IntegerItem('/State', 0x100)) # Connected
		self.service.add_item(TextItem('/ShellyModel', self.shellyModel))

	async def start_service(self):
		if self.service.name is None:
			logger.error("No service name set for shelly device %s channel %d", self._serial, self._channel_id)
			return False
		await self.service.register()
		return True

	async def stop(self):
		# close() unexports the objects and releases the well-known name, but a released
		# name is not a closed connection; the connection this channel was created on (see
		# create()) has to be dropped too, or it leaks. Channels are stopped on every
		# disable, role change and device teardown, so a leak here accumulates for the
		# lifetime of the driver. Drop the connection in finally so a failing close() can't
		# skip it. A channel whose start failed before a handler claimed the service name
		# was never registered on the bus: there is nothing to close and close() would
		# raise, so only close a service that was actually registered.
		try:
			if self.service is not None and self.service.name is not None:
				await self.service.close()
		finally:
			self.service = None
			if self.bus is not None:
				self.bus.disconnect()
				self.bus = None

	# Reinitialize the callbacks without restarting the service.
	async def reinit(self, rpc_callback, restart):
		self._rpc_call = rpc_callback
		self._restart = restart

# Represents a Shelly device, which can be a switch or an energy meter.
# Handles the websocket connection to the Shelly device and provides methods to control it.
# Creates an instance of ShellyChannel for each enabled channel.
class ShellyDevice(object):

	def __init__(self, bus_type=None, serial=None, server=None, event=None):
		self._bus_type= bus_type
		self._serial = serial
		self._event_obj = event
		self._shelly_device = None
		self._shelly_info = None
		self._ws_context = None
		self._aiohttp_session = None
		self._server = server
		self._rpc_lock = asyncio.Lock()
		self._rpc_with_reconnect_lock = asyncio.Lock() # Protects the rpc_call_with_reconnect from being called concurrently
		self._device_lock = asyncio.Lock() # Protects device operations, enabling/disabling channels etc.
		self._init_channel_tasks = {}
		self._reconnecting = False
		self._channels = {}
		self._reconnect_task = None
		self._channel_info = []
		self._capabilities = []
		self._subscribed = None
		self._event = None

	@property
	def event(self):
		return self._event

	def set_event(self, event_str):
		if self._event_obj:
			self._event = event_str
			self._event_obj.set()

	@property
	def server(self):
		if self._shelly_device:
			ip = self._shelly_device.ip_address
			_, port = self._parse_server()
			if port is not None:
				return f"{ip}:{port}"
			return ip
		if self._server:
			return self._server
		return None

	@property
	def is_connected(self):
		return self._shelly_device and self._shelly_device.connected

	@property
	def serial(self):
		return self._serial

	@property
	def shelly_info(self):
		return self._shelly_info

	@property
	def channel_info(self):
		return self._channel_info

	@property
	def active_channels(self):
		return list(self._channels.keys())
	
	def is_supported(self):
		return shelly_handlers.has_functional_handler(self._capabilities)

	def get_product_name_and_id(self):
		# Get product ID from the capabilities
		if any(cap in self._capabilities for cap in self.SWITCHING_CAPABILITIES):
			return "Shelly switch", PRODUCT_ID_SHELLY_SWITCH
		elif 'EM' in self._capabilities:
			return "Shelly EM", PRODUCT_ID_SHELLY_EM
		return "Unknown", 0x0000

	@property
	def serial_or_server(self):
		return self._serial if self._serial else self.server

	async def stop_channel(self, ch):
		async with self._device_lock:
			logger.warning(f"Stopping channel {ch} for shelly device {self._serial}")
			if ch in self._channels:
				# Start channel will await the init task, but outside of the device_lock, so the init task can be active when stop_channel is called.
				await self._cancel_init_channel_task(ch)
				entry = self._channels[ch]
				handlers = entry.get("handlers", {})
				for handler in handlers.values():
					await handler.stop()
				channel_obj = entry.get("channel")
				if channel_obj is not None:
					await channel_obj.stop()
				del self._channels[ch]

	def _parse_server(self):
		if not self._server:
			return None, None
		if self._server.count(":") == 1:
			host, port_str = self._server.rsplit(":", 1)
			if host and port_str.isdigit():
				port = int(port_str)
				if 1 <= port <= 65535:
					return host, port
		return self._server, None

	async def connect(self):
		host, port = self._parse_server()
		if host is None:
			return False
		if port is None:
			options = ConnectionOptions(host, "", "")
		else:
			options = ConnectionOptions(host, "", "", port=port)
		self._aiohttp_session = aiohttp.ClientSession()
		self._ws_context = WsServer()

		try:
			self._shelly_device = await RpcDevice.create(self._aiohttp_session, self._ws_context, options)

			if not self._shelly_device:
				logger.warning("Failed to create shelly device")
				raise ShellyConnectionError()

			try:
				# Let aioshelly manage RPC call timeouts internally to avoid
				# cancelling in-flight RPC futures from an outer timeout wrapper.
				await self._shelly_device.initialize()
			except Exception:
				logger.warning("Failed to initialize shelly device %s", self.serial_or_server)
				raise ShellyConnectionError()

			if not (self._shelly_device.connected and self._shelly_device.initialized):
				logger.warning("Failed to initialize shelly device %s", self.serial_or_server)
				raise ShellyConnectionError()

			# Get device info
			self._shelly_info = await self._get_device_info()
			if not self._shelly_info:
				logger.warning("Failed to get shelly device info for device at %s", self.server)
				raise ShellyConnectionError()
			logger.info("Connected to shelly device %s model %s", self._serial, self._shelly_info.get('model', 'Unknown'))

			# List shelly methods
			methods = await self.list_methods()
			if len(methods) == 0:
				logger.warning("Failed to list shelly methods")
				raise ShellyConnectionError()

			# Will be a list of capabilities, e.g. ['Switch', 'EM', 'Sys']
			# Filter out components that do not support GetStatus
			reported_capabilities = list(set([m.split('.')[0] for m in methods if m.endswith('GetStatus')]))
			if not shelly_handlers.has_functional_handler(reported_capabilities):
				logger.debug(
					"Shelly device %s with capabilities: %s is not supported",
					self._serial,
					reported_capabilities,
				)
				raise ShellyConnectionError()
			self._capabilities = reported_capabilities

			# Fetch device's serial if not known yet
			if not self._serial:
				if 'mac' in self._shelly_info:
					self._serial = self._shelly_info['mac']
					logger.info("Shelly host %s has serial number %s", self.server, self._serial)
				else:
					logger.warning("Failed to get serial number for shelly device at %s", self.server)
					raise ShellyConnectionError()

			# When a device is not supported, do not raise and quit. Instead, set the device info so the discovery service can know it is unsupported.
			# The discovery service will then avoid reconnecting to the device.
			if self.is_supported():
				self._channel_info = await self._get_channels_info()

			return True
		except Exception:
			if self._shelly_device:
				await self._shelly_device.shutdown()
			if self._aiohttp_session:
				await self._aiohttp_session.close()
			self._shelly_device = None
			return False

	async def wait_for_reconnect(self):
		if self._reconnect_task:
			# Avoid self-deadlock if called from inside the reconnect task itself.
			if self._reconnect_task is asyncio.current_task():
				return
			await self._reconnect_task

	def do_reconnect(self):
		if self._reconnecting:
			return False
		self._reconnecting = True
		self._reconnect_task = asyncio.create_task(self._reconnect())
		background_tasks.add(self._reconnect_task)
		self._reconnect_task.add_done_callback(background_tasks.discard)
		def clear_reconnecting(fut):
			self._reconnecting = False
		self._reconnect_task.add_done_callback(clear_reconnecting)

	async def _reconnect(self):
		logger.debug("Reconnecting to shelly device %s", self.serial_or_server)
		if self._shelly_device:
			# Try to ping it a few times first as a quick check.
			# If ping is succesful, there is no need to reinit/refresh the handlers.
			try:
				for i in range(PING_RETRIES):
					if await self.ping_shelly() and self._shelly_device.initialized:
						logger.debug("Ping to shelly device %s successful, no need to reconnect", self.serial_or_server)
						return True
					await asyncio.sleep(1)
			except Exception:
				pass

			# If that fails, shutdown the device, close the http session and try to reconnect.
			try:
				for ch in self._channels.keys():
					channel_obj = self._channels[ch].get("channel")
					if channel_obj is not None and hasattr(channel_obj, "disable"):
						channel_obj.disable()
				async with async_timeout.timeout(2):
					await self._shelly_device.shutdown()
					await self._aiohttp_session.close()
			except Exception:
				pass
		self._shelly_device = None
		# Try reconnecting a few times
		for i in range(CONNECTION_RETRIES):
			if await self.ping_shelly() and self._shelly_device.initialized:
				break
			logger.info("Attempting to reconnect to shelly device %s (%d/%d)", self.serial_or_server, i + 1, CONNECTION_RETRIES)

			if await self.start():
				break

		if not self.is_connected:
			logger.error("Failed to reconnect to shelly device %s", self.serial_or_server)
			self.set_event("disconnected")
			return False
		logger.info("Reconnected to shelly device %s", self.serial_or_server)
		# Reinit all channels
		await asyncio.gather(*(self._reinit_channel_and_handlers(ch) for ch in self._channels))
		return True

	async def _reinit_channel_and_handlers(self, ch):
		# Check if capabilities changed
		cap_changed = False
		handlers = self._channels[ch].get("handlers", {})
		ch_type = self._channels[ch].get("ch_type", None)
		# Capability removed
		for cap in list(handlers.keys()):
			if cap not in self._capabilities:
				cap_changed = True
				break
		# Capability added for which we have a handler
		for cap in self._capabilities:
			if cap not in handlers and shelly_handlers.get_handler_class(cap, ch_type) is not None:
				cap_changed = True
				break

		# Capabilities changed, Stop all channels and let the discovery service refresh the device.
		if cap_changed:
			self.set_event("capabilities_changed")
		else:
			# No capability change, just reinitialize the existing handlers with the new RPC connection.
			channel_obj = self._channels[ch].get("channel")
			await channel_obj.reinit(self.rpc_call_with_reconnect, partial(self.restart_channel, ch))

			# No need to wait for the handlers refresh task.
			for handler in set(handlers.values()):
				task = asyncio.create_task(handler.refresh())
				background_tasks.add(task)
				task.add_done_callback(background_tasks.discard)

	# Get the number of switching and/or metering channels.
	async def _get_channels_info(self):
		channels = {}

		async def add_channels(ch_type, capabilities):
			ch = 0
			while True:
				found = False
				for cap in (c for c in capabilities if c in self._capabilities):
					resp = await self.rpc_call(f"{cap}.GetConfig", {"id": ch})
					if resp is None:
						continue
					found = True
					name = resp.get("name", None)
					index = len(channels)	# The discovery service relies on a unique incremental index for each channel
					channels[index] = {"type": ch_type, "name": name, "id": f'{ch_type}_{ch}'}
					ch += 1
				if not found:
					# No capabilities on this channel number, or the channel doesn't exist at all. Done.
					return

		for kind, caps in shelly_handlers.get_capabilities_by_kind().items():
			await add_channels(kind, caps)

		return channels

	async def start(self):
		async with self._device_lock:
			if self._shelly_device is not None and self._subscribed is self._shelly_device:
				return True

			if not (await self.ping_shelly()):
				if not await self.connect():
					return False

			logger.info(f"Starting shelly device {self.serial_or_server}")

			if not shelly_handlers.has_functional_handler(self._capabilities):
				logger.error("Unsupported Shelly device %s", self._serial)
				return False

			self._shelly_device.subscribe_updates(self.device_updated)
			self._subscribed = self._shelly_device
			return True

	async def start_channel(self, channel):
		ch = None
		handlers = {}
		async with self._device_lock:
			if not self.is_connected:
				# Not connected or in the process of reconnecting.
				return False
			if channel in self._channels:
				# Channel is already active; avoid creating/registering a duplicate service.
				return True
			if channel in self._init_channel_tasks and self._init_channel_tasks[channel] is not None:
				# Should not happen.
				await self._cancel_init_channel_task(channel)
				return False

			logger.info(f"Starting channel {channel} for shelly device {self.serial_or_server}")
			if channel not in self._channel_info:
				logger.error(f"Invalid channel {channel} for shelly device {self.serial_or_server}, which has channels: {self._channel_info}")
				return False

			ch_type = self._channel_info[channel]['type']
			ch_type_id = self._channel_info[channel]['id']
			is_switch = ch_type == 'switch'
			name = f"Shelly {'Switch' if is_switch else 'EM'}"
			id = PRODUCT_ID_SHELLY_SWITCH if is_switch else PRODUCT_ID_SHELLY_EM

			try:
				# Create channel object. The dbus service lives here.
				ch = await ShellyChannel.create(
					bus_type=self._bus_type,
					serial=self._serial,
					channel_type_id=ch_type_id,
					productid=id,
					productName=name,
					server=self._shelly_device.ip_address or self._server,
					shellyModel=self._shelly_info.get('model', 'Unknown')
				)

				# Create handlers for the generic + switching OR EM capabilities
				for cap in self._capabilities:
					cls = shelly_handlers.get_handler_class(cap, ch_type)
					if cls is None:
						continue
					create_new = True

					# Reuse existing handler if the same handler class is used for more capabilities (e.g. EM1 and EM1Data)
					for c in handlers.values():
						if cls == type(c):
							handlers[cap] = c
							create_new = False
							break
					if create_new:
						handler = await shelly_handlers.ShellyHandler.create(
							cap,
							rpc_callback=self.rpc_call_with_reconnect,
							restart_callback=partial(self.restart_channel, channel),
							shelly_channel=ch
						)
						if handler is not None:
							handlers[cap] = handler

			except Exception as e:
				logger.error(
					"Failed to start channel %s for shelly device %s: %s",
					channel,
					self.serial_or_server,
					e,
				)
				for handler in set(handlers.values()):
					try:
						await handler.stop()
					except Exception:
						pass
				if ch is not None:
					try:
						await ch.stop()
					except Exception:
						pass
				return False

			self._channels[channel] = {"channel": ch, "handlers": handlers, "ch_type": ch_type, "ch_num": ch_type_id.split('_')[-1]}

			self._init_channel_tasks[channel] = asyncio.create_task(self._init_channel_and_handlers(channel))
			def clear_start_channel_task(fut):
				self._init_channel_tasks[channel] = None
			self._init_channel_tasks[channel].add_done_callback(clear_start_channel_task)

		# Await the init task outside of the device lock. If the device connection is lost during the init, the reconnect task will call start(), which acquires the device lock.
		# Note that reconnect will not call start_channel().
		return await self._init_channel_tasks.get(channel)

	async def _init_channel_and_handlers(self, channel):
		if channel in self._channels:
			handlers = self._channels[channel].get("handlers", {})
			channel_obj = self._channels[channel].get("channel")
			if channel_obj and handlers:
				try:
					await asyncio.gather(*(handler.ainit() for handler in set(handlers.values())))
					return await channel_obj.start_service()
				except Exception as e:
					logger.error("Failed to initialize channel %s and its handlers: %s", channel, e)
		return False

	async def _cancel_init_channel_task(self, channel):
		if channel in self._init_channel_tasks and self._init_channel_tasks[channel] is not None and not self._init_channel_tasks[channel].done():
			self._init_channel_tasks[channel].cancel()
			try:
				await self._init_channel_tasks[channel]
			except asyncio.CancelledError:
				pass
			except Exception as e:
				logger.error(f"Error while waiting for init_channel task to finish for channel {channel}: {e}")

	async def restart_channel(self, channel):
		await self.stop_channel(channel)
		await self.start_channel(channel)

	async def stop(self):
		for ch in list(self._channels):
			await self.stop_channel(ch)

		async with self._device_lock:
			if self._shelly_device:
				await self._shelly_device.shutdown()
			if self._aiohttp_session:
				await self._aiohttp_session.close()

			self._ws_context = None
			self._shelly_device = None
			self._subscribed = None
			self._aiohttp_session = None
			self.set_event("stopped")

	async def ping_shelly(self):
		if not self.is_connected:
			return False
		try:
			async with self._rpc_lock:
				resp = await self._shelly_device.call_rpc_multiple(
					(("Shelly.GetDeviceInfo", None),), timeout=2
				)
				return len(resp) > 0 and resp[0] is not None
		except Exception as e:
			logger.error("Ping to shelly device %s failed: %s", self.serial_or_server, e)
			return False
		return False

	# RPC call routine that will wait on the reconnect task when the RPC call fails, and will retry the RPC call after reconnection.
	async def rpc_call_with_reconnect(self, method, params=None):
		# Serialize RPC calls from the handlers
		async with self._rpc_with_reconnect_lock:
			resp = None
			if not self.is_connected:
				return None
			while True:
				try:
					resp = await self._rpc_call(method, params)
				except (DeviceConnectionError, TimeoutError):
					logger.debug("Failed to call RPC method on shelly device %s", self.serial_or_server)
					self.do_reconnect()
					try:
						# Reconnection may take a while.
						await asyncio.wait_for(self.wait_for_reconnect(), timeout=120)
					except TimeoutError:
						return None
					if not self.is_connected:
						return None
				except:
					return None
				else:
					return resp

	async def rpc_call(self, method, params=None):
		resp = None
		if not self.is_connected:
			return None
		try:
			resp = await self._rpc_call(method, params)
		except (DeviceConnectionError, TimeoutError):
			logger.error("Failed to call RPC method on shelly device %s", self.serial_or_server)
			self.do_reconnect()
			return None
		except:
			return None
		return resp

	async def _rpc_call(self, method, params=None):
		async with self._rpc_lock:
			# Use aioshelly's own timeout handling to avoid cancelling
			# in-flight per-call futures from an outer timeout context.
			resp_list = await self._shelly_device.call_rpc_multiple(
				((method, params),), timeout=4
			)
			return resp_list[0] if resp_list else None

	async def _get_device_info(self):
		return await self.rpc_call("Shelly.GetDeviceInfo")

	async def list_methods(self):
		resp = await self.rpc_call("Shelly.ListMethods")
		return resp['methods'] if resp and 'methods' in resp else []

	def device_updated(self, cb_device, update_type):
		if update_type == RpcUpdateType.STATUS:
			for ch in self._channels.keys():
				entry = self._channels[ch]
				channel = entry.get("ch_num")
				handlers = entry.get("handlers", {})
				for cap, handler in handlers.items():
					cap = cap.lower()
					key = f'{cap}:{channel}'
					if key in cb_device.status:
						handler.update(cb_device.status[key], cap=cap)

		elif update_type == RpcUpdateType.DISCONNECTED:
			if self._shelly_device:
				logger.warning("Shelly device %s disconnected", self.serial_or_server)
				self.do_reconnect()

		elif update_type == RpcUpdateType.EVENT:
			for event in cb_device.event['events']:
				for channel in self._channels.keys():
					entry = self._channels[channel]
					handlers = entry.get("handlers", {})
					for handler in handlers.values():
						if hasattr(handler, "on_event"):
							handler.on_event(event)
