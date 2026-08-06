# axis_client.py
# Author: Stephane Rey
# Description: Core TCP client for antenna azimuth/elevation control (non-GUI)

import asyncio
import datetime
import logging
from enum import Enum

from antrack.core.axis.axis_protocol import AxisCommand, pack_axis_request, parse_axis_response, raw_az_to_deg, raw_el_to_deg


class ServerStatus(Enum):
    DISCONNECTED = 1
    CONNECTED = 2
    CONNECTING = 3
    DISCONNECTING = 4
    ERROR = 5


class AxisStatus(Enum):
    PARKED = 1
    STOPPED = 2
    ERROR = 3
    MOTORS_OFF = 4
    TRACKING = 5

    MOTION_AZ_STOP = 6
    MOTION_AZ_CW = 7
    MOTION_AZ_CCW = 8

    MOTION_EL_STOP = 9
    MOTION_EL_DOWN = 10
    MOTION_EL_UP = 11

    @property
    def display_name(self):
        name_map = {
            AxisStatus.MOTION_AZ_STOP: 'STOP',
            AxisStatus.MOTION_AZ_CW: 'CW',
            AxisStatus.MOTION_AZ_CCW: 'CCW',
            AxisStatus.MOTION_EL_STOP: 'STOP',
            AxisStatus.MOTION_EL_DOWN: 'DOWN',
            AxisStatus.MOTION_EL_UP: 'UP',
        }
        return name_map.get(self, self.name)
class AntennaStatus:
    def __init__(self):
        self.az = None
        self.el = None
        self.previous_az = None
        self.previous_el = None
        self.az_rate = 0
        self.el_rate = 0
        self.az_setrate = 0
        self.el_setrate = 0
        self.endstop_az = None
        self.endstop_el = None
        self.modbus_status_az = None
        self.modbus_status_el = None
        self.index_az = None
        self.index_el = None
        self.motor_alarm_az = None
        self.motor_alarm_el = None
        self.signal = None
        self.last_update = None


class ServerInfo:
    def __init__(self):
        self.connection: ServerStatus = ServerStatus.DISCONNECTED
        self.server_version: str = None
        self.driver_version_az: str = None
        self.driver_version_el: str = None
        self.last_update = None


class TelemetrySnapshot:
    """
    Snapshot aggregating antenna state and server state.
    """
    def __init__(self, antenna: AntennaStatus, server: ServerInfo):
        # Copie des valeurs pour éviter les effets de bord
        self.antenna = {
            'az': antenna.az,
            'el': antenna.el,
            'az_rate': antenna.az_rate,
            'el_rate': antenna.el_rate,
            'endstop_az': antenna.endstop_az,
            'endstop_el': antenna.endstop_el,
            'modbus_az': antenna.modbus_status_az,
            'modbus_el': antenna.modbus_status_el,
            'az_setrate': antenna.az_setrate,
            'el_setrate': antenna.el_setrate,
            'index_az': antenna.index_az,
            'index_el': antenna.index_el,
            'motor_alarm_az': antenna.motor_alarm_az,
            'motor_alarm_el': antenna.motor_alarm_el,
            'signal': antenna.signal,
            'last_update': antenna.last_update,
        }
        self.server = {
            'connection': server.connection.name if server.connection else None,
            'server_version': server.server_version,
            'driver_version_az': server.driver_version_az,
            'driver_version_el': server.driver_version_el,
            'last_update': server.last_update,
        }

    def to_dict(self):
        return {'antenna': self.antenna, 'server': self.server}



class Axis:
    def __init__(self, ip_address: str, port: int):
        self.ip_address = ip_address
        self.port = port
        self.server_status = ServerStatus.DISCONNECTED
        self.logger = logging.getLogger("AxisCore")
        # Identifiant d'instance (utile si plusieurs Axis coexistent)
        try:
            self.instance_id = f"{id(self):x}"
        except Exception:
            self.instance_id = "unknown"

        self.reader = None
        self.writer = None
        self.antenna = AntennaStatus()
        self.server_info = ServerInfo()
        self.axis_status = {
            'antenna': AxisStatus.STOPPED,
            'azimuth': AxisStatus.MOTION_AZ_STOP,
            'elevation': AxisStatus.MOTION_EL_STOP,
        }

        self.command_futures = {}
        self.command_locks = {}
        self._send_lock = None
        self.read_lock = None
        self._async_loop = None
        # Tâche asyncio pour le keep-alive périodique
        self._keep_alive_task = None
        # Callbacks de notification en cas de déconnexion détectée côté core
        self._disconnect_callbacks = []
        self._status_extended_poll_index = 0

    async def _ensure_async_primitives(self):
        """
        Initialize asyncio-bound primitives lazily inside the active event loop.
        This allows Axis to be constructed from a non-async worker/UI thread.
        """
        loop = asyncio.get_running_loop()
        if self._async_loop is loop and self._send_lock is not None and self.read_lock is not None:
            return
        self._async_loop = loop
        self.command_locks = {cmd: asyncio.Lock() for cmd in AxisCommand}
        self._send_lock = asyncio.Lock()
        self.read_lock = asyncio.Lock()

    async def connect(self):
        if self.server_status != ServerStatus.DISCONNECTED:
            return
        self.server_status = ServerStatus.CONNECTING
        try:
            await self._ensure_async_primitives()
            self.reader, self.writer = await asyncio.open_connection(self.ip_address, self.port)
            self.server_status = ServerStatus.CONNECTED
            self.server_info.connection = ServerStatus.CONNECTED
            try:
                self.logger.info("Axis connect: instance=%s CONNECTED (reader=%s writer=%s)", self.instance_id, bool(self.reader), bool(self.writer))
            except Exception:
                pass

            # Réinitialiser tout état d'attente précédent
            try:
                for fut in list(self.command_futures.values()):
                    try:
                        if fut and not fut.done():
                            fut.set_result(None)
                    except Exception:
                        pass
                self.command_futures.clear()
            except Exception:
                pass

            # 1) Démarrer la tâche de lecture AVANT tout envoi
            asyncio.create_task(self._process_responses())
            # Laisser l'event loop planifier la tâche de lecture
            try:
                await asyncio.sleep(0)
            except Exception:
                pass

            # 2) Handshake léger: CLOCK puis une paire de QUERY avec timeouts courts
            try:
                import asyncio as _aio
                try:
                    await _aio.wait_for(self.send_command(AxisCommand.CLOCK, 0), timeout=0.7)
                except Exception as e:
                    self.logger.info(f"Handshake: CLOCK timeout/err: {e}")
                try:
                    az0 = await _aio.wait_for(self.send_command(AxisCommand.QUERY_AZ), timeout=0.7)
                    el0 = await _aio.wait_for(self.send_command(AxisCommand.QUERY_EL), timeout=0.7)
                    self.logger.info(f"Handshake: initial AZ={az0} EL={el0}")
                except Exception as e:
                    self.logger.info(f"Handshake: QUERY timeout/err: {e}")
            except Exception as e:
                self.logger.info(f"Handshake: exception {e}")

            # 3) Start keep-alive (reduced load)
            try:
                asyncio.create_task(self.start_keep_alive(1.0))
            except Exception as e:
                self.logger.warning(f"Unable to start keep-alive: {e}")

            # 4) Fetch versions in background (non-blocking)
            try:
                asyncio.create_task(self.get_versions())
            except Exception as e:
                self.logger.warning(f"Failed to fetch versions: {e}")

        except Exception as e:
            self.logger.error(f"Connection failed: {e}")
            self.server_status = ServerStatus.ERROR
            self.server_info.connection = ServerStatus.ERROR

    async def disconnect(self):
        # Arrêter la tâche de keep-alive si active
        await self.stop_keep_alive()
        if self.writer:
            self.writer.close()
            await self.writer.wait_closed()
        # Nettoyer les futures en attente
        try:
            for fut in list(self.command_futures.values()):
                try:
                    if fut and not fut.done():
                        fut.set_result(None)
                except Exception:
                    pass
            self.command_futures.clear()
        except Exception:
            pass
        self.server_status = ServerStatus.DISCONNECTED

    async def start_keep_alive(self, interval: float = 0.5):
        """
        Start an asyncio task that periodically sends CLOCK to keep the connection alive.
        """
        if self._keep_alive_task and not self._keep_alive_task.done():
            self.logger.debug("Keep-alive already running, skipping.")
            return

        self.logger.info(f"Starting keep-alive (interval {interval}s)")
        async def _keep_alive_loop():
            try:
                while self.server_status == ServerStatus.CONNECTED:
                    try:
                        res = await self.send_command(AxisCommand.CLOCK, 0)
                        self.logger.debug(f"Keep-alive CLOCK sent (response: {res})")
                    except Exception as e:
                        self.logger.warning(f"Keep-alive intermittent error: {e}")
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                self.logger.debug("Keep-alive cancelled cleanly")
                raise

        self._keep_alive_task = asyncio.create_task(_keep_alive_loop())

    async def stop_keep_alive(self):
        """
        Stop the keep-alive asyncio task if it is running.
        """
        task = self._keep_alive_task
        self._keep_alive_task = None
        if task:
            self.logger.info("Stopping keep-alive")
            try:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    self.logger.debug("Keep-alive task cancelled")
            except Exception as e:
                self.logger.warning(f"Error while stopping keep-alive: {e}")

    # --- Callbacks de déconnexion ---
    def set_disconnect_callback(self, callback):
        """
        Enregistre un callback (callable sans argument) qui sera appelé lorsque
        le core détecte une déconnexion du serveur.
        """
        try:
            if callback not in self._disconnect_callbacks:
                self._disconnect_callbacks.append(callback)
        except Exception:
            pass

    def clear_disconnect_callbacks(self):
        """Supprime tous les callbacks de déconnexion enregistrés."""
        self._disconnect_callbacks.clear()

    def _notify_disconnected(self):
        """Appelle en toute sécurité les callbacks de déconnexion."""
        for cb in list(self._disconnect_callbacks):
            try:
                cb()
            except Exception as e:
                self.logger.warning(f"Erreur lors de l'appel du callback de déconnexion: {e}")

    async def send_command(self, command: AxisCommand, data=0):
        if self.server_status != ServerStatus.CONNECTED:
            try:
                self.logger.warning("send_command refused: instance=%s status=%s cmd=%s", getattr(self, "instance_id", "unknown"), getattr(self.server_status, "name", self.server_status), getattr(command, "name", command))
            except Exception:
                pass
            return None
        await self._ensure_async_primitives()
        async with self._send_lock:
            future = asyncio.get_running_loop().create_future()
            self.command_futures[command] = future
            try:
                # S'assurer que 'data' est un entier non signé 16-bit pour le pack
                val = data
                if not isinstance(val, int):
                    try:
                        val = int(round(float(val)))
                    except Exception:
                        val = 0
                if val < 0:
                    val = 0
                if val > 65535:
                    val = 65535
                msg = pack_axis_request(command, val)
                self.writer.write(msg)
                await self.writer.drain()
                try:
                    return await asyncio.wait_for(future, timeout=0.8)
                except asyncio.TimeoutError:
                    self.command_futures.pop(command, None)
                    try:
                        if not future.done():
                            future.cancel()
                    except Exception:
                        pass
                    try:
                        self.logger.warning("send_command timeout: cmd=%s data=%s", getattr(command, "name", command), val)
                    except Exception:
                        pass
                    return None
            except Exception as e:
                # Clean future if sending failed
                self.command_futures.pop(command, None)
                try:
                    self.logger.error(f"Send command error: {e}")
                except Exception:
                    pass
                return None

    async def _process_responses(self):
        await self._ensure_async_primitives()
        while self.server_status == ServerStatus.CONNECTED:
            try:
                async with self.read_lock:
                    response = await self.reader.readexactly(8)
                    command_type, val = self._parse_response(response)
                    future = self.command_futures.pop(command_type, None)
                    if future and not future.done():
                        future.set_result(val)
            except asyncio.IncompleteReadError:
                self.logger.warning("Response error: connection closed while reading (incomplete frame)")
                self.server_status = ServerStatus.DISCONNECTED
                # Arrêter le keep-alive et notifier
                try:
                    await self.stop_keep_alive()
                except Exception:
                    pass
                # Résoudre toutes les futures en attente pour éviter des blocages/None répétés
                try:
                    for fut in list(self.command_futures.values()):
                        try:
                            if fut and not fut.done():
                                fut.set_result(None)
                        except Exception:
                            pass
                    self.command_futures.clear()
                except Exception:
                    pass
                self._notify_disconnected()
                break
            except Exception as e:
                self.logger.error(f"Response error: {e}")
                # Toute erreur IO critique doit rompre la boucle et notifier
                self.server_status = ServerStatus.DISCONNECTED
                try:
                    await self.stop_keep_alive()
                except Exception:
                    pass
                try:
                    for fut in list(self.command_futures.values()):
                        try:
                            if fut and not fut.done():
                                fut.set_result(None)
                        except Exception:
                            pass
                    self.command_futures.clear()
                except Exception:
                    pass
                self._notify_disconnected()
                break

    def _parse_response(self, response: bytes):
        try:
            return parse_axis_response(response)
        except Exception as e:
            print(f"Response parsing error: {e}")
            return None, None


    # Control commands (avec logs d'ACK)
    async def set_az_speed(self, speed):
        ack = await self.send_command(AxisCommand.SPEED_AZ, speed)
        try:
            if ack is None:
                self.logger.error(f"set_az_speed({speed}) -> ACK=None")
            else:
                self.antenna.az_setrate = float(speed)
                self.logger.debug(f"set_az_speed({speed}) -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def set_el_speed(self, speed):
        ack = await self.send_command(AxisCommand.SPEED_EL, speed)
        try:
            if ack is None:
                self.logger.error(f"set_el_speed({speed}) -> ACK=None")
            else:
                self.antenna.el_setrate = float(speed)
                self.logger.debug(f"set_el_speed({speed}) -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def move_cw(self):
        ack = await self.send_command(AxisCommand.MOVE_CW)
        try:
            if ack is None:
                self.logger.error("move_cw -> ACK=None")
            else:
                self.logger.debug(f"move_cw -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def move_ccw(self):
        ack = await self.send_command(AxisCommand.MOVE_CCW)
        try:
            if ack is None:
                self.logger.error("move_ccw -> ACK=None")
            else:
                self.logger.debug(f"move_ccw -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def move_up(self):
        ack = await self.send_command(AxisCommand.MOVE_UP)
        try:
            if ack is None:
                self.logger.error("move_up -> ACK=None")
            else:
                self.logger.debug(f"move_up -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def move_down(self):
        ack = await self.send_command(AxisCommand.MOVE_DOWN)
        try:
            if ack is None:
                self.logger.error("move_down -> ACK=None")
            else:
                self.logger.debug(f"move_down -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def stop_az(self):
        ack = await self.send_command(AxisCommand.STOP_AZ)
        try:
            if ack is None:
                self.logger.error("stop_az -> ACK=None")
            else:
                self.logger.debug(f"stop_az -> ACK={ack}")
        except Exception:
            pass
        return ack

    async def stop_el(self):
        ack = await self.send_command(AxisCommand.STOP_EL)
        try:
            if ack is None:
                self.logger.error("stop_el -> ACK=None")
            else:
                self.logger.debug(f"stop_el -> ACK={ack}")
        except Exception:
            pass
        return ack


    # status commands - returns true or false
    def isServerConnected(self): return self.server_status == ServerStatus.CONNECTED
    def isServerConnecting(self): return self.server_status == ServerStatus.CONNECTING
    def isServerDisconnected(self): return self.server_status == ServerStatus.DISCONNECTED
    def isServerDisconnecting(self): return self.server_status == ServerStatus.DISCONNECTING
    def isServerError(self): return self.server_status == ServerStatus.ERROR

    async def get_versions(self):
        """
        Interroge les versions côté serveur et drivers, et met à jour ServerInfo.
        """
        try:
            sv = await self.send_command(AxisCommand.QUERY_AXIS_SERVER_VER)
            vz = await self.send_command(AxisCommand.QUERY_AXIS_DRIVER_VER_AZ)
            ve = await self.send_command(AxisCommand.QUERY_AXIS_DRIVER_VER_EL)
            # Conversion simple en chaîne si non None
            self.server_info.server_version = str(sv) if sv is not None else None
            self.server_info.driver_version_az = str(vz) if vz is not None else None
            self.server_info.driver_version_el = str(ve) if ve is not None else None
            self.server_info.connection = self.server_status
            self.server_info.last_update = datetime.datetime.now()
        except Exception as e:
            self.logger.warning(f"get_versions error: {e}")

    async def get_server_info(self):
        """
        Retourne ServerInfo en s'assurant de sa mise à jour minimale.
        """
        if self.server_info.server_version is None and self.server_status == ServerStatus.CONNECTED:
            await self.get_versions()
        return self.server_info

    def snapshot(self) -> TelemetrySnapshot:
        """
        Construit un instantané TelemetrySnapshot (antenne + serveur).
        """
        # Actualiser l'état de connexion
        self.server_info.connection = self.server_status
        return TelemetrySnapshot(self.antenna, self.server_info)

    # high-level queries
    async def get_position(self):
        """
        Récupère l'azimut et l'élévation auprès du serveur et met à jour l'état antenne.
        Retourne un tuple (az, el) de float si disponible, sinon (None, None).
        """
        try:
            az_raw = await self.send_command(AxisCommand.QUERY_AZ)
            el_raw = await self.send_command(AxisCommand.QUERY_EL)

            # Convertir les valeurs brutes 16-bit (0..65535) en degrés (0..360)
            az_f = raw_az_to_deg(az_raw) if az_raw is not None else None
            el_f = raw_el_to_deg(el_raw) if el_raw is not None else None

            # Calcul des vitesses
            now = datetime.datetime.now()
            if self.antenna.last_update and az_f is not None and self.antenna.az is not None:
                dt = max(1e-6, (now - self.antenna.last_update).total_seconds())
                self.antenna.az_rate = (az_f - self.antenna.az) / dt
            if self.antenna.last_update and el_f is not None and self.antenna.el is not None:
                dt = max(1e-6, (now - self.antenna.last_update).total_seconds())
                self.antenna.el_rate = (el_f - self.antenna.el) / dt

            # Mettre à jour l'état local
            if az_f is not None:
                self.antenna.previous_az = self.antenna.az
                self.antenna.az = az_f
            if el_f is not None:
                self.antenna.previous_el = self.antenna.el
                self.antenna.el = el_f
            self.antenna.last_update = now
            return az_f, el_f
        except Exception:
            return None, None

    async def get_status(self):
        """
        Récupère les statuts endstop/modbus/signal et retourne un dict:
        {'endstop_az': int|None, 'endstop_el': int|None, 'modbus_az': int|None, 'modbus_el': int|None, 'signal': int|None}
        """
        status = {
            'endstop_az': None,
            'endstop_el': None,
            'modbus_az': None,
            'modbus_el': None,
            'signal': None,
            'az_setrate': None,
            'el_setrate': None,
            'index_az': None,
            'index_el': None,
            'motor_alarm_az': None,
            'motor_alarm_el': None,
        }

        async def query(command):
            try:
                return await self.send_command(command)
            except Exception:
                return None

        endstop_az = await query(AxisCommand.QUERY_ENDSTOP_AZ)
        endstop_el = await query(AxisCommand.QUERY_ENDSTOP_EL)
        modbus_az = await query(AxisCommand.QUERY_MODBUS_STATUS_AZ)
        modbus_el = await query(AxisCommand.QUERY_MODBUS_STATUS_EL)
        signal = await query(AxisCommand.QUERY_SIGNAL)
        extended_poll_index = int(getattr(self, "_status_extended_poll_index", 0))
        self._status_extended_poll_index = (extended_poll_index + 1) % 4
        speed_az = speed_el = index_az = index_el = alarm_az = alarm_el = None
        if extended_poll_index == 0:
            speed_az = await query(AxisCommand.QUERY_SPEED_AZ)
            speed_el = await query(AxisCommand.QUERY_SPEED_EL)
        elif extended_poll_index == 1:
            index_az = await query(AxisCommand.QUERY_AXIS_INDEX_AZ)
            index_el = await query(AxisCommand.QUERY_AXIS_INDEX_EL)
        elif extended_poll_index == 2:
            alarm_az = await query(AxisCommand.QUERY_AXIS_MOTOR_ALARM_AZ)
            alarm_el = await query(AxisCommand.QUERY_AXIS_MOTOR_ALARM_EL)

        if endstop_az is not None:
            self.antenna.endstop_az = endstop_az
        if endstop_el is not None:
            self.antenna.endstop_el = endstop_el
        if modbus_az is not None:
            self.antenna.modbus_status_az = modbus_az
        if modbus_el is not None:
            self.antenna.modbus_status_el = modbus_el
        if signal is not None:
            self.antenna.signal = signal
        if speed_az is not None:
            self.antenna.az_setrate = float(speed_az)
        if speed_el is not None:
            self.antenna.el_setrate = float(speed_el)
        if index_az is not None:
            self.antenna.index_az = index_az
        if index_el is not None:
            self.antenna.index_el = index_el
        if alarm_az is not None:
            self.antenna.motor_alarm_az = alarm_az
        if alarm_el is not None:
            self.antenna.motor_alarm_el = alarm_el

        status['endstop_az'] = self.antenna.endstop_az
        status['endstop_el'] = self.antenna.endstop_el
        status['modbus_az'] = self.antenna.modbus_status_az
        status['modbus_el'] = self.antenna.modbus_status_el
        status['signal'] = self.antenna.signal
        status['az_setrate'] = self.antenna.az_setrate
        status['el_setrate'] = self.antenna.el_setrate
        status['index_az'] = self.antenna.index_az
        status['index_el'] = self.antenna.index_el
        status['motor_alarm_az'] = self.antenna.motor_alarm_az
        status['motor_alarm_el'] = self.antenna.motor_alarm_el
        return status


class AxisClientPollingAdapter:
    """
    Encapsulates polling loops (positions and statuses) for an Axis client.
    - client: instance providing get_position() and get_status(), and optional Qt signals
              'antenna_position_updated' and 'status_updated'
    - thread_manager: ThreadManager instance to launch/stop threads
    """
    def __init__(self, client, thread_manager):
        self.client = client
        self.thread_manager = thread_manager

    def _cached_antenna_telemetry_payload(self):
        getter = getattr(self.client, "get_antenna_telemetry", None)
        has_position_conversion = hasattr(self.client, "az_position_offset")
        if has_position_conversion and callable(getter):
            try:
                return getter()
            except Exception:
                pass
        backend = getattr(self.client, "backend", None)
        get_telemetry = getattr(backend, "get_telemetry", None)
        if callable(get_telemetry):
            try:
                telemetry = get_telemetry()
                to_dict = getattr(telemetry, "to_dict", None)
                if callable(to_dict):
                    return to_dict()
            except Exception:
                pass
        antenna = getattr(self.client, "antenna", None)
        if antenna is not None:
            try:
                return dict(vars(antenna))
            except Exception:
                pass
        return None

    def _cached_snapshot_payload(self):
        snapshot = getattr(self.client, "snapshot", None)
        has_position_conversion = hasattr(self.client, "az_position_offset")
        if has_position_conversion and callable(snapshot):
            try:
                return snapshot()
            except Exception:
                pass
        backend = getattr(self.client, "backend", None)
        snapshot = getattr(backend, "snapshot", None)
        if callable(snapshot):
            try:
                value = snapshot()
                to_dict = getattr(value, "to_dict", None)
                if callable(to_dict):
                    return to_dict()
                return value
            except Exception:
                pass
        return None

    def start(self, pos_interval: float = 0.2, status_interval: float = 1.0):
        # Position poller (AZ/EL)
        worker_azel = self.thread_manager.start_thread(
            "AxisPositionPoller",
            self._poll_position_loop,
            interval=pos_interval
        )
        worker_azel.error.connect(lambda msg: self._log_error(f"Position polling error: {msg}"))

        # Status poller
        worker_status = self.thread_manager.start_thread(
            "AxisStatusPoller",
            self._poll_status_loop,
            interval=status_interval
        )
        worker_status.error.connect(lambda msg: self._log_error(f"Status polling error: {msg}"))

    def stop(self):
        try:
            self.thread_manager.stop_thread("AxisPositionPoller")
        except Exception:
            pass
        try:
            self.thread_manager.stop_thread("AxisStatusPoller")
        except Exception:
            pass

    def _poll_position_loop(self, interval: float = 0.2):
        import time
        worker = self.thread_manager.get_worker("AxisPositionPoller")
        logger = logging.getLogger("AxisPoller.Position")
        last_hb = time.monotonic()
        ticks = 0
        while worker and not worker.abort:
            cycle_started = time.monotonic()
            try:
                poll_position = getattr(self.client, "poll_position", None) or self.client.get_position
                az, el = poll_position()
                ticks += 1
                if az is not None and el is not None:
                    try:
                        # Emit Qt signal if available (position only)
                        self.client.antenna_position_updated.emit(az, el)
                    except Exception:
                        pass
                # Emit unified “antenna telemetry” payload (positions + endstops + rates)
                try:
                    if hasattr(self.client, "antenna_telemetry_updated"):
                        payload = self._cached_antenna_telemetry_payload()
                        if payload is None:
                            raise RuntimeError("No cached antenna telemetry payload available")
                        self.client.antenna_telemetry_updated.emit(payload)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    logger.warning("Position poll iteration failed: %s", exc)
                except Exception:
                    pass
            cycle_elapsed = max(0.0, time.monotonic() - cycle_started)
            time.sleep(max(0.0, float(interval) - cycle_elapsed))
            worker = self.thread_manager.get_worker("AxisPositionPoller")

    def _poll_status_loop(self, interval: float = 1.0):
        import time
        worker = self.thread_manager.get_worker("AxisStatusPoller")
        logger = logging.getLogger("AxisPoller.Status")
        ticks = 0
        while worker and not worker.abort:
            try:
                poll_status = getattr(self.client, "poll_status", None) or self.client.get_status
                status = poll_status()
                ticks += 1
                if isinstance(status, dict):
                    try:
                        if hasattr(self.client, "status_updated"):
                            self.client.status_updated.emit(status)
                    except Exception:
                        pass
                # Emit a full snapshot if available
                try:
                    if hasattr(self.client, "telemetry_updated"):
                        payload = self._cached_snapshot_payload()
                        if payload is None:
                            raise RuntimeError("No cached telemetry snapshot available")
                        self.client.telemetry_updated.emit(payload)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    logger.warning("Status poll iteration failed: %s", exc)
                except Exception:
                    pass
            time.sleep(interval)
            worker = self.thread_manager.get_worker("AxisStatusPoller")

    def _log_error(self, msg: str):
        logger = getattr(self.client, "logger", None)
        if logger:
            try:
                logger.error(msg)
            except Exception:
                pass
