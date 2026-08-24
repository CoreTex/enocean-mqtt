# Author: Marc Alexandre K. <marcalexandrek-developer@yahoo.fr>
"""this class is a Home Assistant overlay for enoceanmqtt"""

import logging
import copy
import os
import time
import threading
import json
import yaml

import enocean.utils
from enocean.protocol.constants import PACKET, RORG
from enoceanmqtt.communicator import Communicator
from enoceanmqtt.overlays.homeassistant.device_manager import DeviceManager

class HACommunicator(Communicator):
    '''Home Assistant-oriented Communicator subclass for enoceanmqtt'''
    _mqtt_discovery_prefix = None
    _devmgr = None
    _first_mqtt_connect = True
    _system_status_topic = {}
    _dev_name_in_entity = False

    # Cover position tracking
    _cover_positions = {}  # sensor_name -> int (0–100), None = unknown
    _cover_timers = {}     # sensor_name -> threading.Timer
    _cover_moves = {}      # sensor_name -> {start, from_pos, to_pos, duration, sensor, stop_at}
    _cover_anchors = {}    # sensor_name -> {pos, direction, ts}: position before the last move
    _cover_pos_file = None

    def __init__(self, config, sensors):
        # Read mapping file
        mapping_file = config.get('mapping_file')
        if not mapping_file:
            mapping_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'mapping.yaml')
        with open(mapping_file, 'r', encoding="utf-8") as file:
            self._ha_mapping = yaml.safe_load(file)
        logging.info("Mapping file correctly read: %s", mapping_file)

        # Overwrite some of the user-defined device configuration
        # to comply with the overlay requirements
        for cur_sensor in sensors:
            if str(cur_sensor.get('ignore')) not in ("True", "true", "1"):
                # Retrieve EEP-related device configuration
                rorg = cur_sensor['rorg']
                func = cur_sensor['func']
                type_ = cur_sensor['type']
                devcfg = {}
                try:
                    devcfg = self._ha_mapping[rorg][func][type_]['device_config']
                except KeyError:
                    pass

                # Set EEP-related device configuration. An explicit setting in
                # the config file wins, so a single device can deviate from the
                # EEP default (e.g. answering UTE teach-in requests).
                for key in ('command', 'channel', 'log_learn', 'direction', 'answer'):
                    if cur_sensor.get(key) in (None, ''):
                        cur_sensor[key] = devcfg.get(key)

                # Better to work with JSON in HA so force JSON usage
                # Also force publish_rssi, publish_date and persistent
                cur_sensor['publish_json'] = "1"
                cur_sensor['publish_rssi'] = "1"
                cur_sensor['publish_date'] = "1"
                cur_sensor['persistent'] = "1"

        # Create device manager
        self._devmgr = DeviceManager(config)

        # Starting from HA 2024.2.0, device name should not be used in entity names
        # Get how this should be handled as specified by the user
        if str(config.get('ha_dev_name_in_entity')) in ("True", "true", "1"):
            self._dev_name_in_entity = True

        # Retrieve MQTT discovery prefix from configuration and make sure there is a trailing '/'
        self._mqtt_discovery_prefix = config.get('mqtt_discovery_prefix', 'homeassistant/')
        if self._mqtt_discovery_prefix[-1] != '/':
            self._mqtt_discovery_prefix += '/'

        # Init
        super().__init__(config, sensors)

        # Disable Teach-in on startup
        self.enocean.teach_in = False
        logging.info("Auto Teach-in is %s", "enabled" if self.enocean.teach_in else "disabled")

        # Cover position persistence
        config_dir = '/config' if os.path.isdir('/config') else '.'
        self._cover_pos_file = os.path.join(config_dir, 'cover_positions.json')
        self._cover_positions = {}
        self._cover_timers = {}
        self._cover_moves = {}
        self._cover_anchors = {}
        self._cover_lock = threading.RLock()
        self._load_cover_positions()


    #=============================================================================================
    # MQTT CLIENT
    #=============================================================================================
    def _on_connect(self, mqtt_client, _userdata, _flags, return_code):
        '''callback for when the client receives a CONNACK response from the MQTT server.'''
        if return_code == 0:
            logging.info("Succesfully connected to MQTT broker.")
            # listen to enocean send requests
            for cur_sensor in self.sensors:
                mqtt_client.subscribe(cur_sensor['name']+'/req/#')

            # after a reconnect, re-publish states that may have been
            # lost while the connection was down
            if not self._first_mqtt_connect:
                self._republish_state_cache()

            # MQTT operations at startup only
            if self._first_mqtt_connect:
                # Get all device UIDs in DB
                known_uids = self._devmgr.db_list_from_fields('uid')

                # This will discover new added sensors in HA while updating existing sensors
                # configuration when sensor mapping has changed
                for cur_sensor in self.sensors:
                    if str(cur_sensor.get('ignore')) not in ("True", "true", "1"):
                        # Create sensor UID
                        eep = format((cur_sensor['rorg']<<16)+(cur_sensor['func']<<8)+cur_sensor['type'], '06X')
                        try:
                            sender = format(cur_sensor.get('sender'),'08X')
                        except:
                            sender = 'NONE'
                        dev_uid = eep+"_"+format(cur_sensor['address'],'08X')+"_"+sender
                        # Get sensor from DB if it exists
                        sensor_db = self._devmgr.db_get_device_by_field('name', cur_sensor['name'])
                        # Sensor discovery/update
                        cfgtopics = sensor_db.get('cfgtopics', None) if sensor_db else None
                        self._mqtt_discovery_sensor(cur_sensor, cfgtopics)
                        # Remove device from the UID list
                        try:
                            known_uids.remove(dev_uid)
                        except ValueError:
                            pass

                # Delete devices that are no more listed in config file
                logging.debug("List of remaining UIDS: %s", str(known_uids))
                for dev_uid in known_uids:
                    sensor_db = self._devmgr.db_get_device_by_field('uid', dev_uid)
                    # Remove all device's entities
                    if sensor_db:
                        for cfgtopic in sensor_db.get('cfgtopics', []):
                            self.mqtt.publish(f"{self._mqtt_discovery_prefix}{cfgtopic}",
                                               "", retain=True)
                    # Remove the device from the database
                    self._devmgr.db_remove_device_by_field('uid', dev_uid)

                # Add LEARN button in HA
                self._mqtt_discovery_system('learn')

                # LEARN status
                self.mqtt.publish(self._system_status_topic['learn'],
                                  'ON' if self.enocean.teach_in else 'OFF',
                                  retain=True)

                # First MQTT connection is done
                self._first_mqtt_connect = False
        else:
            logging.error("Error connecting to MQTT broker: %s",
                          self.CONNECTION_RETURN_CODE[return_code]
                          if return_code < len(self.CONNECTION_RETURN_CODE) else return_code)

    def _on_mqtt_message(self, _mqtt_client, _userdata, msg):
        '''the callback for when a PUBLISH message is received from the MQTT server.'''
        # Intercept system messages
        if '/__system' in msg.topic:
            self._handle_system_msg(msg)
        # Intercept MQTT delete requests
        elif msg.topic.startswith(self._mqtt_discovery_prefix) and msg.topic.endswith('/config'):
            if len(msg.payload) == 0:
                self._handle_system_msg(msg, delete=True)
        # Device messages
        else:
            # Intercept cover commands for time-based position tracking
            if msg.topic.endswith('/req'):
                try:
                    payload = json.loads(msg.payload.decode('utf-8'))
                    if isinstance(payload, dict) and 'DB1' in payload:
                        for sensor in self.sensors:
                            if msg.topic == sensor['name'] + '/req':
                                if self._is_fsb14_cover(sensor):
                                    self._track_cover_command(sensor, payload)
                                break
                except Exception:
                    pass
            super()._on_mqtt_message(_mqtt_client, _userdata, msg)


    #=============================================================================================
    # SYSTEM
    #=============================================================================================
    def _mqtt_discovery_system(self, attr):
        device_map = copy.deepcopy(self._ha_mapping['system'][attr])
        for entity in device_map:
            cfg = entity['config']
            # Wait for the transmitter ID
            while True:
                try:
                    if self.enocean_sender is not None:
                        break
                except AttributeError:
                    pass
                time.sleep(1)
                logging.info("Waiting for device base ID")

            # Create a unique ID for the entity based on the transmitter ID
            sender = enocean.utils.combine_hex(self.enocean_sender)
            sender_hex = format(sender, '08X')
            uid = 'enoceanmqtt_'+attr+'_'+sender_hex
            cfg['unique_id'] = uid

            # The entity name to be displayed in HA
            cfg['name'] = entity['name']

            # Associate all entities to the device in HA
            cfg['device'] = {}
            cfg['device']['name'] = 'ENOCEANMQTT'
            cfg['device']['identifiers'] = sender_hex
            cfg['device']['model'] = 'Virtual @'+sender_hex
            cfg['device']['manufacturer'] = 'https://github.com/mak-gitdev/HA_enoceanmqtt'

            # The configuration topic defined for MQTT Discovery
            cfgtopic = f"{self._mqtt_discovery_prefix}{entity['component']}/{uid}/config"

            # Append defined entity's topics to the device topic
            for key in cfg:
                if "topic" in key:
                    if cfg[key] not in ("", None):
                        cfg[key] = self.conf['mqtt_prefix']+'__system/'+cfg[key]
                    else:
                        cfg[key] = self.conf['mqtt_prefix']+'__system'

            # Publish the device configuration to MQTT for discovery
            self.mqtt.publish(cfgtopic, json.dumps(cfg), retain=True)
        # listen to HA learn requests
        self.mqtt.subscribe(self.conf['mqtt_prefix']+'__system/'+attr+'/req/#')
        self._system_status_topic[attr] = self.conf['mqtt_prefix']+'__system/'+attr

    def _mqtt_discovery_sensor(self, sensor, prev_sensor_cfgtopics=None):
        '''Publish MQTT discovery configuration to Home Assistant'''
        if prev_sensor_cfgtopics is None:
            prev_sensor_cfgtopics = []
        update = prev_sensor_cfgtopics != []
        rorg = sensor['rorg']
        func = sensor['func']
        type_ = sensor['type']
        eep_dash = f'{rorg:02X}'+'-'+f'{func:02X}'+'-'+f'{type_:02X}'
        is_virtual = str(sensor.get('virtual')) == '1'

        # If the device is supported, retrieve the device mapping.
        # A device may pick an alternative entity set from the mapping with
        # 'ha_variant', e.g. wall switches whose rocker halves control
        # different things depending on how they are wired.
        device_map = None
        variant = sensor.get('ha_variant')
        try:
            if is_virtual:
                device_map = copy.deepcopy(self._ha_mapping[rorg][func][type_]['virtual'])
            elif variant:
                device_map = copy.deepcopy(self._ha_mapping[rorg][func][type_][variant])
            else:
                device_map = copy.deepcopy(self._ha_mapping[rorg][func][type_]['entities'])
        except KeyError:
            pass

        if device_map is None:
            logging.warning('Device not yet supported: %s%s',
                            eep_dash, ' (Virtual).' if is_virtual else \
                                      '. Only RSSI sensor will be available')
            device_map = []

        if not is_virtual:
            # Add RSSI sensor in HA
            device_map += copy.deepcopy(self._ha_mapping['common']['rssi'])
            # Add DATE sensor in HA
            device_map += copy.deepcopy(self._ha_mapping['common']['date'])

        ## Add Per device delete button in HA
        #device_map += copy.deepcopy(self._ha_mapping['system']['delete'])

        eep = format((rorg<<16)+(func<<8)+type_, '06X')
        address = format(sensor['address'],'08X')
        try:
            sender = format(sensor.get('sender'),'08X')
        except:
            sender = 'NONE'
        dev_uid = eep+"_"+address+"_"+sender
        dev_name = "e2m_"+sensor['name'].replace(self.conf['mqtt_prefix'], "").replace("/", "_")
        sensor_cfgtopics = []

        # Delete previous entities that are no more used in loaded mapping
        if update:
            for entity in device_map:
                # Create a unique ID for the entity
                uid = "enocean_"+dev_uid+"_"+entity['name']

                # The configuration topic defined for MQTT Discovery
                cfgtopic = f"{entity['component']}/{uid}/config"

                # Remove the entity from the list of entities to be deleted during update
                if cfgtopic in prev_sensor_cfgtopics:
                    prev_sensor_cfgtopics.remove(cfgtopic)

            # Delete to-be-deleted entities, if any
            for cfgtopic in prev_sensor_cfgtopics:
                self.mqtt.publish(f"{self._mqtt_discovery_prefix}{cfgtopic}", "", retain=True)

        # Loop over all the entities defined in the device
        for entity in device_map:
            # A name should be defined in mapping. If not, generate one.
            if str(entity.get('name')).lower() in ("none", ""):
                entity['name'] = str(int(time.time()))
            # Select the entity configuration
            cfg = entity['config']

            # Create a unique ID for the entity
            uid = "enocean_"+dev_uid+"_"+entity['name']
            cfg['unique_id'] = uid

            # The entity name to be displayed in HA
            if self._dev_name_in_entity:
                cfg['name'] = dev_name+'_'+entity['name']
            else:
                cfg['name'] = entity['name']

            # Associate all entities to the device in HA
            cfg['device'] = {}
            cfg['device']['name'] = dev_name
            cfg['device']['identifiers'] = address if address != 'FFFFFFFF' else dev_uid

            # Use EEP-level defaults from mapping, then per-sensor overrides from conf
            try:
                eep_devcfg = self._ha_mapping[rorg][func][type_]['device_config']
            except (KeyError, TypeError):
                eep_devcfg = {}
            default_model = eep_dash+" @"+address if address != 'FFFFFFFF' else \
                            eep_dash+' (VIRTUAL) / '+sender+'->'+address
            cfg['device']['model'] = sensor.get('ha_model') or \
                                     eep_devcfg.get('model', default_model)
            cfg['device']['manufacturer'] = sensor.get('ha_manufacturer') or \
                                            eep_devcfg.get('manufacturer', 'EnOcean')
            cfg['device']['configuration_url'] = 'http://tools.enocean-alliance.org/EEPViewer/profiles/'+\
                                                 eep_dash.replace("-","/")+'/'+\
                                                 eep_dash+'.pdf'

            # The configuration topic defined for MQTT Discovery
            cfgtopic = f"{entity['component']}/{uid}/config"

            # List of entities configuration topics for later component deletion/update
            sensor_cfgtopics.append(cfgtopic)

            # Append defined entity's topics to the device topic
            for key in cfg:
                if "topic" in key:
                    if cfg[key] not in ("", None):
                        cfg[key] = sensor['name']+"/"+cfg[key]
                    else:
                        cfg[key] = sensor['name']

            # Publish the device configuration to MQTT for discovery
            self.mqtt.publish(f"{self._mqtt_discovery_prefix}{cfgtopic}",
                              json.dumps(cfg), retain=True)

        if sensor_cfgtopics:
            # Subscribe to one config topic so that we can detect when MQTT delete is pressed
            self.mqtt.subscribe(f"{self._mqtt_discovery_prefix}{sensor_cfgtopics[0]}/#")
            # Subscribe to system message topic (per-device)
            self.mqtt.subscribe(sensor['name']+'/__system/#')

        # Add/update device to the database
        self._devmgr.db_upsert_device(sensor, dev_uid, 'cfgtopics', sensor_cfgtopics)
        logging.info("Device %s (UID: %s / EEP: %s) %s device database",
                     sensor['name'], dev_uid, eep_dash,
                     'updated on' if update else 'added to')

    def _handle_system_msg(self, msg, delete=False):
        '''Handle system-related MQTT messages'''
        if delete:
            # This indicates a delete request and it should be only done
            # on MQTT discovery configuration topics
            # Retrieve targeted configuration topic
            cfgtopic = msg.topic.split(self._mqtt_discovery_prefix)[1]
            # Remove the sensor from the database
            self._devmgr.db_remove_device_by_field('cfgtopics', cfgtopic)
        else:
            # Retrieve system request target
            [target_name, prop] = [msg.topic.split('/__system')[i] for i in (0,-1)]
            # Global system request
            if target_name == self.conf['mqtt_prefix'][:-1]:
                # Handle learn request
                if prop == "/learn/req":
                    self.enocean.teach_in = msg.payload.decode('UTF-8') == 'ON'
                    self.mqtt.publish(self._system_status_topic['learn'],
                                      'ON' if self.enocean.teach_in else 'OFF',
                                      retain=True)
            ## Device system request
            #else:
                #sensor = self._devmgr.db_get_device_by_name(target_name)
                #action = msg.payload.decode('UTF-8')
                #logging.debug("Action %s received for sensor %s", action, str(sensor['name']))
                #if sensor not in ([], None):
                    ## Handle delete sensor request
                    #if action == "delete":
                        ## Remove all sensor's entities
                        #for cfgtopic in sensor['cfgtopics']:
                            #self.mqtt.publish(f"{self._mqtt_discovery_prefix}{cfgtopic}",
                                               #"", retain=True)
                        ## Remove the sensor from the database
                        #self._devmgr.db_remove_device_by_address(sensor['address'])


    #=============================================================================================
    # COVER POSITION TRACKING
    #=============================================================================================
    def _load_cover_positions(self):
        try:
            with open(self._cover_pos_file, 'r') as f:
                self._cover_positions = json.load(f)
            logging.info("Loaded cover positions from %s: %s", self._cover_pos_file,
                         self._cover_positions)
        except (FileNotFoundError, json.JSONDecodeError):
            self._cover_positions = {}

    def _save_cover_positions(self):
        try:
            with open(self._cover_pos_file, 'w') as f:
                json.dump(self._cover_positions, f)
        except Exception as exc:
            logging.warning("Could not save cover positions: %s", exc)

    def _cover_travel_times(self, sensor):
        '''Return (travel_time_up, travel_time_down, slat_time) for a cover.'''
        travel_time_up   = float(sensor.get('ha_travel_time_up')   or 30)
        travel_time_down = float(sensor.get('ha_travel_time_down') or
                                 sensor.get('ha_travel_time_up')   or 30)
        # ha_slat_time: seconds at the START of each move where slats open/close
        # before actual travel begins — position stays unchanged during this phase.
        slat_time = float(sensor.get('ha_slat_time') or 0)
        return travel_time_up, travel_time_down, slat_time

    def _track_cover_command(self, sensor, payload):
        '''Called on every cover req message and on actuator movement feedback.
        Updates position tracking and starts timer.'''
        with self._cover_lock:
            name = sensor['name']
            db1 = int(payload.get('DB1', 0))
            ha_target = payload.get('HA_TARGET')  # set_position target (None for open/close)
            if ha_target is not None:
                ha_target = int(ha_target)

            travel_time_up, travel_time_down, slat_time = self._cover_travel_times(sensor)

            # Cancel any running timer and compute mid-travel position
            self._cancel_cover_timer(name)
            current_pos = self._cover_positions.get(name)

            if db1 == 0:  # STOP — position already updated by _cancel_cover_timer
                return

            if db1 == 1:  # UP → open → toward 100%
                direction = 'up'
                start_pos = current_pos if current_pos is not None else 0
                target_pos = ha_target if ha_target is not None else 100
                effective_travel = max(0.0, travel_time_up - slat_time)
                duration = slat_time + (target_pos - start_pos) / 100.0 * effective_travel
                needs_stop = ha_target is not None
            elif db1 == 2:  # DOWN → close → toward 0%
                direction = 'down'
                start_pos = current_pos if current_pos is not None else 100
                target_pos = ha_target if ha_target is not None else 0
                effective_travel = max(0.0, travel_time_down - slat_time)
                duration = slat_time + (start_pos - target_pos) / 100.0 * effective_travel
                needs_stop = ha_target is not None
            else:
                return

            # Remember where this move started so that the actuator's runtime
            # feedback telegram can later correct our time-based estimate.
            self._cover_anchors[name] = {
                'pos': start_pos,
                'direction': direction,
                'ts': time.monotonic(),
            }

            duration = max(0.0, duration)
            if duration <= 0:
                self._set_cover_position(sensor, target_pos)
                return

            self._cover_moves[name] = {
                'start':          time.monotonic(),
                'from_pos':       start_pos,
                'to_pos':         target_pos,
                'duration':       duration,
                'slat_time':      slat_time,
                'effective_travel': duration - slat_time,
                'sensor':         sensor,
                'needs_stop':     needs_stop,
                'direction':      direction,
            }
            timer = threading.Timer(duration, self._on_cover_complete, args=[name])
            timer.daemon = True
            timer.start()
            self._cover_timers[name] = timer
            logging.info("Cover %s: moving from %s%% toward %d%%, duration=%.1fs (slat=%.1fs)",
                         name, current_pos, target_pos, duration, slat_time)

    def _cancel_cover_timer(self, name):
        '''Cancel running timer; compute and store mid-travel position.'''
        with self._cover_lock:
            timer = self._cover_timers.pop(name, None)
            if timer:
                timer.cancel()
            move = self._cover_moves.pop(name, None)
            if move:
                elapsed = time.monotonic() - move['start']
                slat_time = move.get('slat_time', 0)
                eff_travel = move.get('effective_travel', move['duration'])
                if elapsed <= slat_time or eff_travel <= 0:
                    # Still in slat phase — shutter hasn't moved yet
                    pos = move['from_pos']
                else:
                    fraction = min((elapsed - slat_time) / eff_travel, 1.0)
                    pos = move['from_pos'] + (move['to_pos'] - move['from_pos']) * fraction
                pos = round(max(0, min(100, pos)))
                self._cover_positions[name] = pos
                self._publish_cover_pos(move['sensor'], pos)
                self._save_cover_positions()
                logging.info("Cover %s: stopped mid-travel at %d%%", name, pos)

    def _drop_cover_move(self, name):
        '''Cancel running timer and forget the move without publishing an
        estimate (used when authoritative feedback arrives).'''
        with self._cover_lock:
            timer = self._cover_timers.pop(name, None)
            if timer:
                timer.cancel()
            return self._cover_moves.pop(name, None)

    def _set_cover_position(self, sensor, pos):
        '''Store and publish an authoritative cover position.'''
        with self._cover_lock:
            self._cover_positions[sensor['name']] = pos
            self._publish_cover_pos(sensor, pos)
            self._save_cover_positions()

    def _on_cover_complete(self, name):
        '''Timer callback: movement finished, set final position.'''
        with self._cover_lock:
            move = self._cover_moves.pop(name, None)
            self._cover_timers.pop(name, None)
            if not move:
                return
            target_pos = move['to_pos']
            sensor = move['sensor']
            self._set_cover_position(sensor, target_pos)
            logging.info("Cover %s: movement complete, position=%d%%", name, target_pos)

        # For set_position: auto-send STOP to FSB14 so motor actually stops.
        # Skip for end-stop targets (0% and 100%) — let FSB14 run to mechanical end stop.
        if move.get('needs_stop') and target_pos not in (0, 100):
            stop_sensor = copy.copy(sensor)
            stop_sensor['data'] = {'DB3': 0, 'DB2': 0, 'DB1': 0, 'DB0': 8}
            destination = [(sensor['address'] >> i * 8) & 0xff for i in reversed(range(4))]
            self._send_packet(stop_sensor, destination, None)
            logging.info("Cover %s: sent auto-STOP at position %d%%", name, target_pos)

    def _publish_cover_pos(self, sensor, pos):
        '''Publish position to CMD4 so HA MQTT cover updates.'''
        retain = str(sensor.get('persistent')) in ("True", "true", "1")
        self._mqtt_publish_state(sensor['name'] + '/CMD4',
                                 json.dumps({'POS': pos}), retain=retain)

    #=============================================================================================
    # COVER FEEDBACK FROM ACTUATOR (Eltako FSB14)
    #=============================================================================================
    # The FSB14 reports every movement, no matter whether it was triggered by
    # radio or by a wired wall switch:
    #   - F6 0x01 / 0x02      movement started (up / down)
    #   - A5 00 tt tt dd 0A   stopped mid-travel after tt (100 ms units) in direction dd
    #   - F6 0x70 / 0x50      top / bottom end position reached (sent at relay-off)
    def _is_fsb14_cover(self, sensor):
        return (sensor.get('rorg') == 0xA5 and sensor.get('func') == 0x3F and
                sensor.get('type') == 0x7F)

    def _handle_unparsed_packet(self, packet, sensor, mqtt_json):
        '''Give Eltako FSB14 feedback telegrams a meaning; fall back to
        diagnostics-only publishing for everything else.'''
        if self._is_fsb14_cover(sensor) and packet.packet_type == PACKET.RADIO:
            if packet.rorg == RORG.RPS and len(packet.data) >= 2:
                status = packet.data[1]
                if status in (0x01, 0x02):
                    self._on_cover_feedback_start(
                        sensor, 'up' if status == 0x01 else 'down')
                    self._publish_diag(sensor, mqtt_json)
                    return
                if status in (0x70, 0x50):
                    self._on_cover_feedback_endstop(
                        sensor, 100 if status == 0x70 else 0)
                    self._publish_diag(sensor, mqtt_json)
                    return
            elif (packet.rorg == RORG.BS4 and len(packet.data) >= 5 and
                    packet.data[4] & 0x08):  # LRN bit set = data telegram
                runtime_s = ((packet.data[1] << 8) | packet.data[2]) / 10.0
                direction = packet.data[3]  # 1=up, 2=down
                if direction in (1, 2):
                    self._on_cover_feedback_runtime(
                        sensor, runtime_s, 'up' if direction == 1 else 'down')
                    self._publish_diag(sensor, mqtt_json)
                    return
        super()._handle_unparsed_packet(packet, sensor, mqtt_json)

    def _on_cover_feedback_start(self, sensor, direction):
        '''Actuator reports movement start. Starts tracking for moves that were
        not initiated through MQTT (wall switch), so manual moves are tracked too.'''
        with self._cover_lock:
            name = sensor['name']
            move = self._cover_moves.get(name)
            if move:
                if move.get('direction') == direction:
                    # Already tracked (MQTT-initiated move, radio confirmation)
                    return
                # Direction changed mid-move (e.g. wall switch pressed while moving)
            logging.info("Cover %s: actuator reports move %s", name, direction)
            self._track_cover_command(sensor, {'DB1': 1 if direction == 'up' else 2})

    def _on_cover_feedback_endstop(self, sensor, pos):
        '''Actuator reached an end position — authoritative, recalibrates any drift.
        Note: sent when the FSB14 relay switches off, possibly minutes after the
        shutter physically reached the end stop.'''
        with self._cover_lock:
            name = sensor['name']
            move = self._cover_moves.get(name)
            if move and (move.get('direction') == 'up') != (pos == 100):
                # A new move in the opposite direction is already being tracked;
                # this is a stale relay-off report of the previous run.
                logging.info("Cover %s: ignoring stale end position report (%d%%)", name, pos)
                return
            self._drop_cover_move(name)
            self._cover_anchors.pop(name, None)
            self._set_cover_position(sensor, pos)
            logging.info("Cover %s: end position feedback -> %d%%", name, pos)

    def _on_cover_feedback_runtime(self, sensor, runtime_s, direction):
        '''Actuator reports the measured runtime of a finished movement —
        more accurate than our wall-clock estimate, so use it to correct
        the position.'''
        with self._cover_lock:
            name = sensor['name']
            self._drop_cover_move(name)

            # Anchor = position before the move this runtime report belongs to
            anchor = self._cover_anchors.pop(name, None)
            if anchor and anchor.get('direction') == direction and \
                    time.monotonic() - anchor.get('ts', 0) < 600:
                from_pos = anchor['pos']
            else:
                # Untracked move (e.g. start telegram missed): apply the
                # delta to the last known position.
                from_pos = self._cover_positions.get(name)
                if from_pos is None:
                    from_pos = 0 if direction == 'up' else 100

            travel_time_up, travel_time_down, slat_time = self._cover_travel_times(sensor)
            travel = travel_time_up if direction == 'up' else travel_time_down
            effective_travel = max(0.1, travel - slat_time)
            delta = max(0.0, runtime_s - slat_time) / effective_travel * 100.0
            pos = from_pos + delta if direction == 'up' else from_pos - delta
            pos = round(max(0, min(100, pos)))
            self._set_cover_position(sensor, pos)
            logging.info("Cover %s: runtime feedback %.1fs %s from %s%% -> %d%%",
                         name, runtime_s, direction, from_pos, pos)

    #=============================================================================================
    # MQTT TO ENOCEAN
    #=============================================================================================
    def _send_packet(self, sensor, destination, command=None,
                     negate_direction=False, learn_data=None):
        '''Send packet; emulate the release telegram of a real rocker switch.

        Physical EnOcean switches always send a release telegram when the
        button is let go. Some actuators depend on it: an Eltako FUD14
        dimmer treats a press without release as "button held" and starts
        an endless dim ramp. FSR14 relays switch on the press and ignore
        the release, so sending it is always safe.'''
        super()._send_packet(sensor, destination, command,
                             negate_direction, learn_data)
        if learn_data is None and sensor.get('rorg') == 0xF6:
            data = sensor.get('data') or {}
            if data.get('EB') == 1:
                release_sensor = copy.copy(sensor)
                release_sensor['data'] = {'R1': 0, 'EB': 0, 'R2': 0, 'SA': 0,
                                          'T21': data.get('T21', 1), 'NU': 0}
                timer = threading.Timer(
                    0.15, super()._send_packet, args=[release_sensor, destination])
                timer.daemon = True
                timer.start()

    #=============================================================================================
    # ENOCEAN TO MQTT
    #=============================================================================================
    def _publish_mqtt(self, sensor, mqtt_json):
        '''Publish decoded packet content to MQTT'''
        ## Present the device to HA if it is the first time it is seen
        #if not self._devmgr.db_search_device_by_address(sensor['address']):
            #self._mqtt_discovery_sensor(sensor)

        # Publish the packet
        super()._publish_mqtt(sensor, mqtt_json)
