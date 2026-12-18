# SPDX-License-Identifier: GPL-3.0-only
# CC1 ACE2 extension and adaptations (2026-12-07).
# Native AFC integration: AFCProject (upstream copyright 2026, GPLv3).
# Protocol implementation lineage: decay71/multiACE via AFC_ACE2.py.
# Earlier CC1 integration: shawn-makes-stuff/cosmoace_afc; see THIRD_PARTY.md.
"""ACE 2 Pro extension for COSMOS CC1. Unit hooks activate at klippy:ready.
Uses native AFC transport, reactor and state management.
"""
from functools import wraps
from types import MethodType, SimpleNamespace
import json
import math
import hashlib
import inspect
import textwrap
import os
import re
import shutil
import tempfile
import uuid

VERSION = '2.9.2'
ACE2_MAX_SPEED = 100.0
ACE2_SPEED_KEYS = ('max_feed_speed', 'feed_speed', 'retract_speed', 'load_approach_speed')
INITIAL_APPROACH_CLEARANCE = 50
INITIAL_MIN_DISTANCE = 100
INITIAL_PARK_RESERVE = 20  # Extra clearance for insertion-relative automatic staging (mm).
INITIAL_MOTOR_TOLERANCE = 10
INITIAL_CORRECTION_MAX = 300
FEED_INFO_KEY = 'cc1_signed_feed_info'
SENSOR_MASK_KEY = 'cc1_verified_sensor_mask'
EJECT_STATUS_KEY = 'cc1_explicit_eject_status'
EJECT_LIVE_KEY = 'cc1_verified_eject_live_status'
INITIAL_STATUS_KEY = 'cc1_explicit_initial_status'
INITIAL_IDLE_KEY = 'cc1_initial_idle'
INITIAL_DIAG_KEY = 'cc1_initial_validation'
RFID_FEED_KEY = 'cc1_rfid_verified_feed_slot'


def _signed32(value):
    if type(value) is not int or not (0 <= value <= 0xffffffff or
            0xffffffff80000000 <= value <= 0xffffffffffffffff):
        raise ValueError('invalid CMD76 int32')
    value &= 0xffffffff
    return value - 0x100000000 if value >= 0x80000000 else value


def _proto_fields(payload, native):
    """Strict framing using the native parser; proto3 scalar defaults are legal.

    Round-trip all fields to reject malformed lengths/varints and partial parses.
    Only the varint and embedded-message wires in the documented schema are used.
    """
    fields = native['pb_decode'](payload)
    varint = native['pb_varint']
    encoded = bytearray()
    for key, entries in fields.items():
        if not 1 <= key < (1 << 29):
            raise ValueError('invalid protobuf field number')
        for wire, value in entries:
            encoded.extend(varint((key << 3) | wire))
            if wire == 0 and type(value) is int and 0 <= value <= 0xffffffffffffffff:
                encoded.extend(varint(value))
            elif wire == 2 and isinstance(value, bytes):
                encoded.extend(varint(len(value)) + value)
            else:
                raise ValueError('unexpected protobuf wire')
    if bytes(encoded) != payload:
        raise ValueError('truncated or noncanonical protobuf')
    return fields


def _proto_scalar(fields, key):
    entries = fields.get(key, [(0, 0)])
    if len(entries) != 1 or entries[0][0] != 0 or type(entries[0][1]) is not int:
        raise ValueError('invalid scalar field %d' % key)
    return entries[0][1]


def _status_fields(payload, native):
    # Reverse-engineered ace_com proto3: WorkState IDLE=1, BUSY=2;
    # SlotState READY=0, FilamentState EMPTY=0. Missing scalars default to 0,
    # but never invent missing repeated slot records or an idle WorkState.
    fields = _proto_fields(payload, native)
    if set(fields) - set(range(1, 10)) or len(fields.get(9, [])) != 4:
        raise ValueError('CMD6 requires four real slot records and known schema')
    work = _proto_scalar(fields, 1)
    if work not in (1, 2):
        raise ValueError('CMD6 work state not idle/assist: %s' % work)
    if any(_proto_scalar(fields, i) != 0 for i in (5, 6)):
        raise ValueError('factory identify not off on both readers')
    assist = _proto_scalar(fields, 7)
    if not 0 <= assist <= 0xffffffff:
        raise ValueError('invalid assist count')
    for i in (3, 4, 8):
        _proto_scalar(fields, i)
    if 2 in fields:
        if len(fields[2]) != 1 or fields[2][0][0] != 2:
            raise ValueError('invalid dryer record')
        dry = _proto_fields(fields[2][0][1], native)
        if set(dry) - {1, 2, 3, 4}:
            raise ValueError('unexpected dryer fields')
        for i in dry:
            _proto_scalar(dry, i)
    states = []
    for wire, raw in fields[9]:
        if wire != 2:
            raise ValueError('invalid slot record')
        sub = _proto_fields(raw, native)
        if set(sub) - {1, 2}:
            raise ValueError('unknown slot fields')
        state, filament = (_proto_scalar(sub, i) for i in (1, 2))
        if state not in (0, 1, 2, 3, 4) or filament not in (0, 1, 2):
            raise ValueError('moving/error/identifying slot')
        states.append(state)
    return work, assist, states


def _initial_status(work, assist, states):
    if any(state not in (0, 3) for state in states):
        raise ValueError('moving/error/identifying slot')
    idle = work == 1 and assist == 0 and all(state == 0 for state in states)
    if not idle and not (work in (1, 2) and 3 in states):
        raise ValueError('CMD6 busy or assist not confirmed stopped')
    return idle


def _verified_rows(payload, native):
    # CMD76 proto3 may encode a zero-valued idle row as an empty submessage.
    # Still require four actual records; no padded or fabricated counters.
    fields = _proto_fields(payload, native)
    if set(fields) != {1} or len(fields[1]) != 4:
        raise ValueError('CMD76 requires four real rows')
    rows = []
    for wire, raw in fields[1]:
        if wire != 2:
            raise ValueError('invalid feed info record')
        sub = _proto_fields(raw, native)
        if set(sub) - {1, 2, 3}:
            raise ValueError('unknown feed info fields')
        rows.append(dict(zip(('steps', 'length', 'decoder'),
                         (_signed32(_proto_scalar(sub, i)) for i in (1, 2, 3)))))
    return rows


def validate_ace_speed(value, label='ACE2 motor speed'):
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f'{label}: expected a speed in mm/s') from exc
    if not math.isfinite(value) or not 1 <= value <= ACE2_MAX_SPEED:
        raise ValueError(f'{label}: stock ACE 2 Pro allows 1–{ACE2_MAX_SPEED:g} mm/s')
    return value


def validate_ace_speed_config(unit, raw):
    # Inspect explicit config too: native AFC clamps feed/retract to its
    # configurable ceiling before we see the runtime values.
    for key in ACE2_SPEED_KEYS:
        if key in raw:
            validate_ace_speed(raw[key], key)
        validate_ace_speed(getattr(unit, key), key)


def install_speed_ceiling(unit):
    # Both synchronous and asynchronous native ACE2 requests use this encoder.
    # Guard the original float before native conversion to an integer, including
    # manual feed tests and update-speed requests. Never affect dryer fan speed.
    native = unit._make_connection.__func__.__globals__['ACE2Connection']
    namespace = native.send_command.__globals__
    original = namespace['method_to_v2']
    if getattr(original, '_cc1_stock_speed_ceiling', False):
        return
    @wraps(original)
    def checked(method, params):
        if method in ('feed_filament', 'unwind_filament', 'update_feeding_speed',
                      'start_feed_assist', 'start_rollback_assist'):
            default = 10 if method.endswith('_assist') else 50
            validate_ace_speed((params or {}).get('speed', default))
        return original(method, params)
    checked._cc1_stock_speed_ceiling = True
    namespace['method_to_v2'] = checked


def install_decoder(unit):
    """Add verified motion/sensor fields to the native decoder's result."""
    native = unit._make_connection.__func__.__globals__
    # Check the real factory/parser namespace rather than assume a package alias.
    connection = native['ACE2Connection']
    native = connection._parse_frames.__globals__
    if (native['Cmd'].GET_FEED_INFO != 76 or native['Cmd'].GET_SENSOR_STATE != 73
            or native['Cmd'].GET_STATUS != 6):
        raise ValueError('unsupported ACE2 CMD76 API')
    original = native['v2_response_to_v1']
    if getattr(original, '_cc1_decoder', False):
        return
    if not all(callable(native.get(k)) for k in ('pb_decode', 'pb_varint', 'v2_response_to_v1')):
        raise ValueError('unsupported ACE2 decoder API')

    @wraps(original)
    def decode(cmd, seq, payload, logger=None):
        result = original(cmd, seq, payload, logger)
        if cmd == 76 and result.get('code') == 0:
            try:
                rows = _verified_rows(payload, native)
            except (ValueError, TypeError, KeyError, IndexError, OverflowError):
                pass  # Native diagnostic result stays available, not for motion.
            else:
                result['result'][FEED_INFO_KEY] = rows
        elif cmd == 73 and result.get('code') == 0:
            try:
                fields = native['pb_decode'](payload)
                [(wire, mask)] = fields[1]
                if (set(fields) == {1} and wire == 0 and type(mask) is int
                        and 0 <= mask < (1 << 17)
                        and payload == native['pb_varint'](8) + native['pb_varint'](mask)):
                    result['result'][SENSOR_MASK_KEY] = mask
            except (ValueError, TypeError, KeyError, IndexError, OverflowError):
                pass
        elif cmd == 6 and result.get('code') == 0:
            try:
                work, assist, states = _status_fields(payload, native)
                if states.count(4) == 1 and all(v in (0,4) for v in states):
                    result['result']['cc1_verified_rollback_assist'] = True
                # Explicit nonzero IDLE is mandatory. READY/EMPTY and no-assist
                # are legal omitted proto3 scalars, never missing slot records.
                if work == 1 and assist == 0 and all(state == 0 for state in states):
                    result['result'][EJECT_STATUS_KEY] = True
                if assist == 0 and all(state in (0, 2) for state in states):
                    result['result'][EJECT_LIVE_KEY] = True
                # Optional RFID scan evidence only; not a motion acceptance flag.
                # A legitimately loaded lane may remain armed in Feed Assist.
                if work == 2 and states.count(1) == 1 and all(v in (0, 1, 3) for v in states):
                    result['result'][RFID_FEED_KEY] = states.index(1)
                idle = _initial_status(work, assist, states)
                result['result'][INITIAL_STATUS_KEY] = True
                result['result'][INITIAL_IDLE_KEY] = idle
                result['result'][INITIAL_DIAG_KEY] = 'idle' if idle else 'assist'
            except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
                result['result'][INITIAL_DIAG_KEY] = str(exc) + '; CMD6=' + payload.hex()
        return result
    decode._cc1_decoder = True
    native['v2_response_to_v1'] = decode


# Display-only verified samples. Never supply these to any motion or safety
# check. A sample may be a baseline or an intermediate sample of a failed move.
def _valid_encoder_rows(rows):
    return (isinstance(rows, list) and len(rows) == 4 and all(
        isinstance(r, dict) and set(r) == {'steps', 'length', 'decoder'}
        and all(type(v) is int for v in r.values()) for r in rows))


def _encoder_connection(unit, ace, serial):
    return (serial is not None and unit._ace is ace and ace.connected
            and ace._serial is serial)


def _remember_encoder_sample(unit, ace, serial, result, source='operation'):
    rows = result.get(FEED_INFO_KEY) if isinstance(result, dict) else None
    if _encoder_connection(unit, ace, serial) and _valid_encoder_rows(rows):
        unit._cc1_encoder_cache = (ace, serial, [dict(r) for r in rows], source)
        unit._cc1_encoder_query = (ace, serial, 'sample')


def _cached_encoder_sample(unit):
    cached = getattr(unit, '_cc1_encoder_cache', None)
    if cached and _encoder_connection(unit, cached[0], cached[1]):
        return [dict(r) for r in cached[2]], cached[3]
    return None, None


class CC1:
    """One configured ACE2 unit; bind existing extensions at ready."""
    def __init__(self, config):
        self.printer = config.get_printer()
        self.unit_name = config.get('unit')
        self.auto_initial_distance = config.getboolean('auto_initial_distance', True)
        self.sync_unload_mm = config.getint('sync_unload_mm', 100, minval=50, maxval=150)
        self.sensor_approach_mm = config.getfloat('sensor_approach_mm', 50., minval=0.)
        if not math.isfinite(self.sensor_approach_mm):
            raise config.error('sensor_approach_mm must be finite')
        self.bowden_overshoot = config.getfloat('bowden_overshoot', 300., minval=0.)
        if not math.isfinite(self.bowden_overshoot):
            raise config.error('bowden_overshoot must be finite')
        self._calibration_review = {}
        self._calibration_activity = {}
        self._settings_review = {}
        self.gcode = self.printer.lookup_object('gcode')
        self.gcode.register_command('CC_ACE_INFO', self.cmd_info,
                                    desc='Read native ACE2 sensors and encoder data (no motion)')
        self._activation_state = 'pending'
        self.printer.register_event_handler('klippy:ready', self._activate)

    def _activate(self):
        if self._activation_state != 'pending':
            return
        self._activation_state = 'binding'
        registered = []
        try:
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            if unit.type != 'ACE2' or not unit.lanes:
                raise ValueError('CC1 requires a native ACE2 unit with lanes')
            if any(getattr(unit, flag, False) for flag in (
                    '_cc1_preview_bound', '_cc1_load_preview_bound',
                    '_cc1_eject_preview_bound', '_cc1_heat_preview_bound')):
                raise ValueError('CC1 unit already bound')
            raw = self.printer.lookup_object('configfile').get_status(
                unit.afc.reactor.monotonic())['config']
            raw = {name.lower(): values for name, values in raw.items()}
            validate_ace_speed_config(unit, raw.get('afc_ace2 ' + self.unit_name.lower(), {}))
            install_speed_ceiling(unit)
            # Native command registration rejects duplicates; never replace AFC commands.
            for name, handler in (
                    ('AFC_ACE_BYPASS', self.cmd_bypass_preview),
                    ('CC_ACE_CONFIRM_PARK', self.cmd_confirm_park),
                    ('AFC_ACE_PARK_CALIBRATE', self.cmd_park_calibrate_preview),
                    ('CC_ACE_BOWDEN_CALIBRATE', self.cmd_bowden_calibrate_preview),
                    ('CC_ACE_SUPPLY_PREPARE', self.cmd_supply_prepare),
                    ('CC_ACE_SUPPLY_MEASURE', self.cmd_supply_measure),
                    ('CC_ACE_SUPPLY_CANCEL', self.cmd_supply_cancel),
                    ('CC_ACE_SUPPLY_SAVE', self.cmd_supply_save),
                    ('CC_ACE_REFRESH_PARKED_SPOOL', self.cmd_refresh_parked_spool),
                    ('AFC_ACE_CALIBRATION_APPLY', self.cmd_bowden_apply_preview),
                    ('AFC_ACE_CALIBRATION_DISCARD', self.cmd_bowden_discard_preview),
                    ('AFC_ACE_EJECT_ACK', self.cmd_eject_ack_preview),
                    ('CC_ACE_FEED_INFO', self.cmd_feed_info),
                    ('CC_ACE_SET_VENDOR', self.cmd_set_vendor),
                    ('AFC_ACE_SETTINGS_READ', self.cmd_settings_read),
                    ('AFC_ACE_SETTINGS_APPLY', self.cmd_settings_apply),
                    ('AFC_ACE_SETTINGS_DISCARD', self.cmd_settings_discard),
                    ('AFC_ACE_SETTINGS_RESTART', self.cmd_settings_restart)):
                self.gcode.register_command(name, handler, desc='CC1 ACE2 extension')
                registered.append(name)
            bind_restore_preview(unit.afc, raw)
            bind_load_preview(unit, self.bowden_overshoot, self.sensor_approach_mm)
            bind_unload_preview(unit, self.sync_unload_mm)()
            bind_parallel_heat_preview(unit)
            bind_eject_preview(unit)
            bind_runout_scope(unit)
            if getattr(unit, "skip_factory_autostage", False) and str(raw.get("afc_ace2 " + self.unit_name.lower(), {}).get("skip_factory_autostage", "")).lower() == "true":
                bind_initial_feed(unit, auto_distance=self.auto_initial_distance)
            bind_manual_park_recovery(unit, raw)
            bind_runout_policy(unit)
            self._activation_state = 'active'
        except Exception as exc:
            self._activation_state = 'failed'
            for name in registered:
                self.gcode.register_command(name, None)
            # A partially bound unit must not be used. RESTART after correcting config.
            self.printer.invoke_shutdown('CC1 ACE2 activation failed: ' + str(exc))


    def get_status(self, eventtime=None):
        # Read-only capability and existing review state; no transport or polling.
        review = self._calibration_review
        # Explicit public fields only: never expose the config path or digest.
        public = {key: review[key] for key in (
            'state', 'id', 'lane', 'section', 'old', 'unload', 'proposed',
            'spread', 'save_available') if key in review}
        public['rows'] = [dict(encoder=e, motor=m) for e, m in review.get('rows', [])]
        unit = self._encoder_unit()
        recovery = (dict(supported=True, operation_active=bool(unit._operation_active),
                         in_toolchange=bool(unit.afc.in_toolchange)) if unit is not None else None)
        return {'activation': self._activation_state, 'unit': self.unit_name, 'version': VERSION,
                'park_recovery': recovery,
                'vendor_edit_supported': unit is not None and bool(getattr(unit.afc, 'prep_done', False)),
                'calibration_state': review.get('state'), 'calibration': public,
                'calibration_activity': dict(self._calibration_activity),
                'supply_calibration': supply_public(unit),
                'encoder': self._encoder_status(),
                'encoder_diagnostic': self._encoder_diagnostic(),
                'settings_values': self._settings_snapshot(unit),
                'settings': {k: self._settings_review[k] for k in ('state','id','rows','backup')
                             if k in self._settings_review}}

    def _encoder_unit(self):
        if self._activation_state == 'active':
            return self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
        return None

    def _encoder_status(self):
        # Read-only snapshot, not a live measurement. No transport here.
        unit = self._encoder_unit()
        return _cached_encoder_sample(unit)[0] if unit is not None else None

    def _encoder_diagnostic(self):
        unit = self._encoder_unit()
        if unit is None:
            return {'state': 'unavailable', 'source': None}
        rows, source = _cached_encoder_sample(unit)
        query = getattr(unit, '_cc1_encoder_query', None)
        state = (query[2] if query and query[2] in ('timeout', 'error')
                 and _encoder_connection(unit, query[0], query[1])
                 else 'sample' if rows is not None else 'unavailable')
        return {'state': state, 'source': source}

    def cmd_feed_info(self, gcmd):
        from extras.AFC_ACE2 import ACETimeoutError
        unit = ace = serial = None
        try:
            if self._activation_state != 'active' or gcmd.get('UNIT', self.unit_name) != self.unit_name:
                raise ValueError('CC1 unit not active')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            afc = unit.afc
            ace = unit._ace
            serial = ace._serial if ace else None
            # Feed Assist on the currently loaded lane is normal even at idle.
            # This exception is diagnostic-only; never use cached counters for motion.
            def assist_owner():
                active = set(unit._feed_assist_active)
                if not active:
                    return None
                lane = unit.lanes.get(afc.current)
                if (lane is None or not lane.tool_loaded
                        or lane.extruder_obj.lane_loaded != lane.name
                        or active != {unit._get_slot(lane.name)}):
                    raise ValueError('diagnostics require consistent loaded Feed Assist owner')
                return (lane.name, unit._get_slot(lane.name))
            owner = assist_owner()
            def guard():
                if (not serial or unit._ace is not ace or not ace.connected or ace._serial is not serial
                        or self.printer.is_shutdown() or afc.function.in_print()
                        or afc.function.is_paused() or afc.function.is_printing(check_movement=True)
                        or afc.in_toolchange or getattr(unit, '_cc1_supply_session', None)
                        or unit._rollback_assist_active or assist_owner() != owner):
                    raise ValueError('diagnostics require idle connected ACE2')
            if unit._operation_active:
                raise ValueError('ACE2 operation active')
            guard()
            install_decoder(unit)
            def stationary():
                guard()
                status = ace.get_status(timeout=2.)
                guard()
                idle = status.get(EJECT_STATUS_KEY) is True and status.get('status') == 'ready'
                # Same verified CMD6 schema as independent-slot operations.
                # -1 is not a real slot: only the confirmed loaded slot may assist.
                if not idle and not (owner is not None and
                        _stationary_target(status, -1, owner[1])):
                    raise ValueError('diagnostics require verified idle ACE2 or loaded Feed Assist')
            with unit._operation():
                stationary()
                try:
                    result = ace.send_command('get_feed_info', timeout=2.)
                except ACETimeoutError:
                    # No fabricated zero counters and no motor command/retry.
                    # Only a CMD76 timeout with independently verified idle
                    # may fall back to a historical sample of this session.
                    stationary()
                    unit._cc1_encoder_query = (ace, serial, 'timeout')
                    rows, _ = _cached_encoder_sample(unit)
                    text = 'CC1 ACE2 CMD76 timed out; '
                    if rows is None:
                        text += 'no verified encoder readings in this connection session.'
                    else:
                        text += 'last verified sample (historical, may be intermediate): ' + json.dumps(rows)
                    gcmd.respond_info(text)
                    return
                stationary()
                rows = result.get(FEED_INFO_KEY)
                if not _valid_encoder_rows(rows):
                    raise ValueError('verified encoder data unavailable')
                _remember_encoder_sample(unit, ace, serial, result, 'diagnostic')
            gcmd.respond_info('CC1 ACE2 encoder counters read (snapshot): ' + json.dumps(rows))
        except Exception as exc:
            # Never erase or promote an earlier historical sample on a failed
            # refresh. The exception still reaches the caller unchanged.
            if unit is not None and _encoder_connection(unit, ace, serial):
                unit._cc1_encoder_query = (ace, serial, 'error')
            raise gcmd.error('CC_ACE_FEED_INFO: ' + str(exc))

    def _settings_unit(self, gcmd):
        if gcmd.get('UNIT', self.unit_name) != self.unit_name or self._activation_state != 'active':
            raise ValueError('CC1 unit not active')
        unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
        afc = unit.afc
        if (unit._operation_active or getattr(unit, '_cc1_supply_session', None)
                or afc.function.is_printing(check_movement=True)
                or not unit.lanes or set(unit.lanes) != set(afc.lanes)
                or self._calibration_review.get('state') in ('ready', 'applied')):
            raise ValueError('Settings require idle AFC and no pending calibration')
        status = self.printer.lookup_object('configfile').get_status(afc.reactor.monotonic())
        if status.get('save_config_pending'):
            raise ValueError('Pending SAVE_CONFIG changes')
        _calibration_present_lanes(unit, unit._ace, unit._ace._serial)
        return unit

    def _settings_snapshot(self, unit):
        # Same native runtime attributes as the checked edit review. Never
        # acquire the G-code mutex, query the ACE, read CFG or create a review.
        if unit is None or not unit.lanes:
            return None
        try:
            return self._settings_rows(unit, None)
        except (AttributeError, TypeError, ValueError, StopIteration):
            # Incomplete/unsupported topology must not break other status fields.
            return None

    def _settings_rows(self, unit, raw):
        # Bounds are local UI guardrails, not extra CFG options.
        rows = []
        def add(obj, section, key, low, high, kind='float', ident=None):
            value = getattr(obj, key)
            row = dict(key=ident or key, option=key, section=section, value=value,
                       min=low, max=high, kind=kind, editable=False, source='local')
            if raw is None:
                # Display only, even when idle. Editing requires a fresh
                # explicit CFG review with the existing write safeguards.
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError('Effective value unavailable')
                row['source'] = 'runtime'
                rows.append(row)
                return
            try:
                _panel_settings_replace(raw, section, key, value, value, kind)
                if not low <= value <= high:
                    raise ValueError('Current value outside panel bounds')
                row['editable'] = True
            except ValueError as exc:
                row['reason'] = str(exc)
            rows.append(row)
        minimum_hub = INITIAL_MIN_DISTANCE + 1 if getattr(unit, '_cc1_initial_bound', False) else 50  # final geometry checked jointly
        for name, lane in sorted(unit.lanes.items()):
            add(lane, 'AFC_lane '+name, 'dist_hub', minimum_hub, 3000, ident='dist_hub_'+name)
        lane = next(iter(unit.lanes.values()))
        hub, ext = lane.hub_obj, lane.extruder_obj
        if any(l.hub_obj is not hub or l.extruder_obj is not ext for l in unit.lanes.values()):
            raise ValueError('Expected shared hub and extruder')
        for key, low, high in [('afc_bowden_length',50,3000),('hub_clear_move_dis',1,500)]:
            add(hub, 'AFC_hub '+hub.name, key, low, high)
        for key, low, high in [('feed_speed',1,min(unit.max_feed_speed, ACE2_MAX_SPEED)),('retract_speed',1,min(unit.max_feed_speed, ACE2_MAX_SPEED)),('load_approach_speed',1,min(unit.max_feed_speed, ACE2_MAX_SPEED)),('load_approach_length',0,500),('load_gear_push',0,100),('eject_buffer',0,1000)]:
            add(unit, 'AFC_ACE2 '+self.unit_name, key, low, high)
        for key, low, high in [('tool_stn',1,200),('tool_load_speed',1,50)]:
            add(ext, 'AFC_extruder '+ext.name, key, low, high)
        add(ext, 'AFC_extruder '+ext.name, 'tool_unload_speed', 5, _sync_unload_speed_max(unit), 'int')
        if getattr(unit, '_cc1_initial_bound', False) and getattr(unit, '_cc1_auto_initial_distance', False):
            for name, lane in sorted(unit.lanes.items()):
                value = initial_length(unit, lane)
                rows.append(dict(key='initial_target_'+name, option='initial_target',
                                 section='AFC_lane '+name, value=value, min=INITIAL_MIN_DISTANCE,
                                 max=value, kind='int', editable=False, source='derived',
                                 hub_reserve=hub.hub_clear_move_dis + INITIAL_PARK_RESERVE))
        elif getattr(unit, '_cc1_initial_bound', False):
            add(unit, 'AFC_ACE2 '+self.unit_name, 'stage_initial_dist',INITIAL_MIN_DISTANCE,
                initial_limit((l.dist_hub for l in unit.lanes.values()), hub.hub_clear_move_dis),'int')
            rows[-1]['hub_reserve'] = hub.hub_clear_move_dis
        add(self,'ace2_cc1','sync_unload_mm',50,150,'int')
        add(self,'ace2_cc1','sensor_approach_mm',0,500)
        add(self,'ace2_cc1','bowden_overshoot',0,1000)
        # One user-facing length; keep native AFC's compatibility key in sync.
        common = next(r for r in rows if r['key']=='afc_bowden_length')
        common['unload_value'] = hub.afc_unload_bowden_length
        if raw is not None:
            try:
                _panel_settings_replace(raw, common['section'], 'afc_unload_bowden_length',
                                        common['unload_value'], common['unload_value'], 'float')
            except ValueError as exc:
                common.update(editable=False, reason=str(exc))
        return rows

    def cmd_settings_read(self, gcmd):
        try:
            if self._settings_review.get('state') == 'applied':
                raise ValueError('Restart required')
            unit = self._settings_unit(gcmd)
            path, raw = _main_config_bytes(self.printer)
            rows = self._settings_rows(unit, raw)
            self._settings_review = dict(state='ready', id=uuid.uuid4().hex, rows=rows,
                                         path=path, digest=hashlib.sha256(raw).hexdigest())
            gcmd.respond_info('Settings review ready; no file changed')
        except Exception as exc:
            raise gcmd.error('Settings read refused: '+str(exc)) from exc

    def _settings_match(self, gcmd, state):
        review = self._settings_review
        if review.get('state') != state or gcmd.get('ID','') != review.get('id'):
            raise ValueError('No matching settings review')
        if gcmd.get('UNIT',self.unit_name) != self.unit_name:
            raise ValueError('Wrong unit')
        return review

    def cmd_settings_apply(self, gcmd):
        try:
            review = self._settings_match(gcmd,'ready')
            unit = self._settings_unit(gcmd)
            data = gcmd.get('DATA','')
            if len(data)>8192 or not re.fullmatch('[0-9a-fA-F]+',data):
                raise ValueError('Invalid settings payload')
            changes = json.loads(bytes.fromhex(data).decode('utf-8'))
            if not isinstance(changes,dict) or not changes:
                raise ValueError('Expected nonempty settings map')
            path, raw = _main_config_bytes(self.printer)
            if path != review['path'] or hashlib.sha256(raw).hexdigest() != review['digest']:
                raise ValueError('printer.cfg changed; read again')
            rows = self._settings_rows(unit,raw)
            if rows != review['rows']:
                raise ValueError('Effective settings changed; read again')
            bykey = {r['key']:r for r in rows}
            if getattr(unit, '_cc1_initial_bound', False):
                geometry = {'stage_initial_dist', *('dist_hub_'+n for n in unit.lanes)}
                if (geometry | {'hub_clear_move_dis'}).intersection(changes):
                    if geometry.intersection(changes) and any(l.prep_state or l.load_state or l.tool_loaded for l in unit.lanes.values()):
                        raise ValueError('Empty all lanes before changing initial/hub distances')
                    auto = getattr(unit, '_cc1_auto_initial_distance', False)
                    if auto and 'stage_initial_dist' in changes:
                        raise ValueError('Initial target is derived from each lane hub distance and park distance')
                    proposed = changes.get('stage_initial_dist', unit.stage_initial_dist)
                    # Check the final geometry, including simultaneous edits to
                    # every lane. The review's original bounds still protect
                    # all other options; only this dependent maximum changes.
                    park = changes.get('hub_clear_move_dis', bykey['hub_clear_move_dis']['value'])
                    maximum = initial_limit((changes.get('dist_hub_'+n, l.dist_hub)
                                             for n,l in unit.lanes.items()), park,
                                            reserve=INITIAL_PARK_RESERVE if auto else 0)
                    if not auto:
                        if (type(proposed) not in (int,float) or not math.isfinite(proposed)
                                or int(proposed) != proposed or not INITIAL_MIN_DISTANCE <= proposed <= maximum):
                            raise ValueError('Initial length outside park clearance limit (max %d mm)' % maximum)
                        bykey['stage_initial_dist'] = dict(bykey['stage_initial_dist'], max=maximum)
            updated = raw
            for key, value in changes.items():
                r = bykey.get(key)
                if key in ACE2_SPEED_KEYS[1:] and type(value) in (int, float):
                    validate_ace_speed(value, key)
                if (not r or not r['editable'] or type(value) not in (int,float)
                        or not math.isfinite(value) or not r['min'] <= value <= r['max']
                        or r['kind']=='int' and type(value) is not int):
                    raise ValueError('Invalid or read-only setting: '+key)
                if value != r['value']:
                    updated,_ = _panel_settings_replace(updated,r['section'],r['option'],r['value'],value,r['kind'])
                    if key == 'afc_bowden_length':
                        updated,_ = _panel_settings_replace(updated,r['section'],'afc_unload_bowden_length',
                                                             r['unload_value'],value,'float')
            if updated != raw:
                backup = _write_reviewed_config(path,raw,updated)
                review.update(state='applied',backup=backup)
                gcmd.respond_info('Settings saved; RESTART required')
            else:
                self._settings_review = {}
        except Exception as exc:
            raise gcmd.error('Settings apply refused: '+str(exc)) from exc

    def cmd_settings_discard(self, gcmd):
        try:
            self._settings_match(gcmd,'ready')
            self._settings_review = {}
        except Exception as exc:
            raise gcmd.error(str(exc)) from exc

    def cmd_settings_restart(self, gcmd):
        try:
            self._settings_match(gcmd,'applied')
            self._settings_unit(gcmd)
            self.gcode.run_script_from_command('RESTART')
        except Exception as exc:
            raise gcmd.error(str(exc)) from exc

    def cmd_set_vendor(self, gcmd):
        """Set native AFC product metadata (legacy string or structured payload); no motion."""
        try:
            if self._activation_state != 'active' or gcmd.get('UNIT', '') != self.unit_name:
                raise ValueError('CC1 unit not active')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            name = gcmd.get('LANE', '')
            if name not in unit.lanes or name not in unit.afc.lanes:
                raise ValueError('Unknown lane')
            if not unit.afc.prep_done:
                raise ValueError('AFC PREP must finish before saving spool metadata')
            if unit._operation_active or unit.afc.in_toolchange:
                raise ValueError('Finish active filament movement before editing spool metadata')
            data = gcmd.get('DATA', '')
            if not re.fullmatch('[0-9a-fA-F]+', data):
                raise ValueError('Invalid vendor payload')
            payload = json.loads(bytes.fromhex(data).decode('utf-8'))
            if isinstance(payload, str):
                payload = {'vendor': payload}
            elif not isinstance(payload, dict) or set(payload) != {'vendor', 'name', 'filament_id'}:
                raise ValueError('Invalid filament metadata payload')
            params = {'LANE': name}
            for key, value in payload.items():
                if not isinstance(value, str) or any(not ch.isprintable() for ch in value):
                    raise ValueError('Filament metadata must be printable text')
                if key == 'filament_id' and (len(value)>128 or any(ch.isspace() for ch in value)):
                    raise ValueError('Invalid filament ID')
                params[key.upper()] = value.strip()
            # Native command receives parsed values; never interpolate user text in G-code.
            cmd = self.gcode.create_gcode_command('SET_FILAMENT_INFO', 'SET_FILAMENT_INFO', params)
            unit.afc.spool.cmd_SET_FILAMENT_INFO(cmd)
            gcmd.respond_info('Filament metadata saved: ' + name)
        except Exception as exc:
            raise gcmd.error('CC_ACE_SET_VENDOR: ' + str(exc)) from exc

    def cmd_info(self, gcmd):
        try:
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            if (unit.type != 'ACE2' or unit._operation_active or unit.afc.function.in_print()
                    or unit._rollback_assist_active):
                raise ValueError('diagnostics require a native ACE2 unit without active transport or print')
            ace = unit._ace
            if not ace or not ace.connected:
                raise ValueError('ACE2 is not connected')
            install_decoder(unit)
            status = ace.get_status(timeout=2.)
            result = ace.send_command('get_feed_info', timeout=2.)
            lanes = []
            for name, lane in unit.lanes.items():
                hub = lane.hub_obj
                lanes.append({'lane': name, 'slot': unit._slot_map.get(name),
                              'hub_pin': bool(hub and hub.switch_pin and not hub.is_virtual_pin()),
                              'hub': hub.state if hub else None,
                              'toolhead': lane.get_toolhead_pre_sensor_state(),
                              'park_mm': hub.hub_clear_move_dis if hub else None,
                              'dist_hub': lane.dist_hub,
                              'initial_target_mm': initial_length(unit, lane) if getattr(unit, '_cc1_initial_bound', False) else None,
                              'afc_bowden_length': hub.afc_bowden_length if hub else None,
                              'afc_unload_bowden_length': hub.afc_unload_bowden_length if hub else None,
                              'tool_unload_speed': lane.extruder_obj.tool_unload_speed})
            gcmd.respond_info(json.dumps({'version': VERSION, 'unit': self.unit_name,
                'settings': {'ace2_max_speed': ACE2_MAX_SPEED, 'sync_unload_mm': self.sync_unload_mm,
                    'bowden_overshoot': self.bowden_overshoot,
                    'sensor_approach_mm': self.sensor_approach_mm,
                    'feed_speed': unit.feed_speed, 'retract_speed': unit.retract_speed,
                    'load_approach_length': unit.load_approach_length,
                    'load_approach_speed': unit.load_approach_speed,
                    'load_gear_push': unit.load_gear_push},
                'slots': status.get('slots'), 'feed_info': result.get('feed_info'),
                'signed_feed_info': result.get(FEED_INFO_KEY), 'initial_feed_info': result.get(FEED_INFO_KEY),
                'initial_bound': getattr(unit, '_cc1_initial_bound', False),
                'initial_validation': status.get(INITIAL_DIAG_KEY),
                'initial_idle': status.get(INITIAL_IDLE_KEY),
                'eject_idle': status.get(EJECT_STATUS_KEY),
                'eject_live': status.get(EJECT_LIVE_KEY),
                'initial_sync': getattr(unit, '_cc1_initial_debug', None), 'lanes': lanes}, default=str))
        except Exception as exc:
            raise gcmd.error('CC_ACE_INFO: ' + str(exc))


    def cmd_bypass_preview(self, gcmd):
        """Existing panel command body; not registered until integration."""
        try:
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            if gcmd.get('UNIT', self.unit_name) != self.unit_name:
                raise ValueError('unknown CC1 unit')
            if getattr(unit, '_cc1_supply_session', None):
                raise ValueError('Finish or cancel ACE supply calibration first')
            bypass_preview(unit, gcmd)
        except Exception as exc:
            raise gcmd.error('Bypass: ' + str(exc)) from exc

    def cmd_confirm_park(self, gcmd):
        """Explicit physical acknowledgement, never a motor reset."""
        try:
            if gcmd.get('UNIT', '') != self.unit_name or gcmd.get_int('PARKED', 0) != 1:
                raise ValueError('explicit unit and PARKED=1 required')
            if self._activation_state != 'active' or any(r.get('state') == 'applied' for r in (self._settings_review, self._calibration_review)):
                raise ValueError('extension inactive or restart required')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            if gcmd.get_int('RECOVER', 0, minval=0, maxval=1):
                recover_manual_park(unit, gcmd.get('LANE', ''), gcmd)
            else:
                confirm_manual_park(unit, gcmd.get('LANE', ''))
            gcmd.respond_info('Manual park confirmed: ' + gcmd.get('LANE'))
        except Exception as exc:
            raise gcmd.error('Manual park: ' + str(exc)) from exc

    def _supply_unit(self, gcmd):
        if gcmd.get('UNIT', '') != self.unit_name or self._activation_state != 'active':
            raise ValueError('unknown or inactive CC1 unit')
        unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
        if not getattr(unit, '_cc1_initial_bound', False):
            raise ValueError('Supply calibration requires CC1 initial staging')
        if (unit._operation_active or unit._cc1_initial_active is not None
                or unit._cc1_initial_uncertain is not None or unit._cc1_native_depth):
            raise ValueError('ACE transport active or previous stop unconfirmed')
        return unit

    def _supply_match(self, gcmd, states):
        unit = self._supply_unit(gcmd)
        session = unit._cc1_supply_session
        if (not session or session['state'] not in states
                or gcmd.get('ID', '') != session['id']):
            raise ValueError('No matching supply calibration; refresh dialog')
        return unit, session

    def cmd_refresh_parked_spool(self, gcmd):
        """Repair metadata for an already parked lane without staging it again."""
        try:
            unit = self._supply_unit(gcmd)
            if unit._cc1_supply_session:
                raise ValueError('Finish or cancel supply calibration first')
            name = gcmd.get('LANE', '')
            if name not in unit.lanes:
                raise ValueError('Unknown lane')
            result = refresh_parked_spool(unit, name)
            gcmd.respond_info(json.dumps(result))
        except Exception as exc:
            raise gcmd.error('Parked spool metadata: '+str(exc)) from exc

    def cmd_supply_prepare(self, gcmd):
        try:
            unit = self._supply_unit(gcmd)
            if unit._cc1_supply_session or any(r.get('state') in ('ready','applied')
                    for r in (self._settings_review, self._calibration_review)):
                raise ValueError('Finish existing calibration or settings review first')
            lane = gcmd.get('LANE', '')
            if lane not in unit.lanes:
                raise ValueError('Unknown lane')
            all_lanes = bool(gcmd.get_int('ALL', 0, minval=0, maxval=1))
            supply_prepare(self.printer, unit, lane, all_lanes)
            gcmd.respond_info('Supply calibration prepared; insert filament, then confirm measurement')
        except Exception as exc:
            raise gcmd.error('Supply calibration: '+str(exc)) from exc

    def cmd_supply_measure(self, gcmd):
        try:
            unit, session = self._supply_match(gcmd, ('prepared',))
            # A second, distinct confirmation is required before motion.
            if gcmd.get_int('INSERTED', 0, minval=0, maxval=1) != 1:
                raise ValueError('Confirm filament inserted to the drive gears')
            self._begin_calibration('supply', unit)
            try:
                supply_measure(unit, session, self._calibration_progress)
                self._calibration_activity.update(state='completed')
            except Exception as exc:
                self._calibration_activity.update(state='failed', error=str(exc))
                raise
            gcmd.respond_info(json.dumps(supply_public(unit)))
        except Exception as exc:
            raise gcmd.error('Supply calibration: '+str(exc)) from exc

    def cmd_supply_cancel(self, gcmd):
        try:
            unit, session = self._supply_match(gcmd, ('prepared','ready','failed','interrupted'))
            supply_cancel(unit, session)
            self._calibration_activity = {}
            gcmd.respond_info('Supply calibration cancelled; no config changed')
        except Exception as exc:
            raise gcmd.error('Supply calibration cancel: '+str(exc)) from exc

    def cmd_supply_save(self, gcmd):
        try:
            unit, session = self._supply_match(gcmd, ('ready','applied'))
            supply_save(self.printer, unit, session)
            gcmd.respond_info('Supply distance saved; restarting Klipper')
            _supply_release(unit, session)
            try:
                self.gcode.run_script_from_command('RESTART')
            except Exception:
                # Config is already saved. Keep transport reserved until a
                # subsequent explicit restart; do not write the CFG again.
                unit._cc1_supply_session = session
                _supply_reserve(unit, session)
                raise
        except Exception as exc:
            raise gcmd.error('Supply calibration save: '+str(exc)) from exc

    def _begin_calibration(self, kind, unit):
        self._calibration_activity = {'kind': kind, 'state': 'running',
                                      'started': unit.afc.reactor.monotonic()}

    def _calibration_progress(self, lane, current, total):
        self._calibration_activity.update(lane=lane, current=current, total=total)

    def cmd_park_calibrate_preview(self, gcmd):
        """Run native-serialized park calibration; publish read-only progress."""
        begun = False
        try:
            if gcmd.get('UNIT', self.unit_name) != self.unit_name:
                raise ValueError('unknown CC1 unit')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            names = gcmd.get('LANES', 'ALL')
            self._begin_calibration('park', unit)
            begun = True
            result = calibration_batch_preview(unit, names, self.bowden_overshoot,
                                               gcmd=gcmd, progress=self._calibration_progress)
            gcmd.respond_info(json.dumps(result))
            self._calibration_activity.update(state='completed')
        except Exception as exc:
            if begun:
                self._calibration_activity.update(state='failed', error=str(exc))
            raise gcmd.error('Park calibration: ' + str(exc)) from exc

    def cmd_bowden_calibrate_preview(self, gcmd):
        """Measure and prepare a review; do not write until explicit apply."""
        if self._settings_review.get("state") in ("ready", "applied"):
            raise gcmd.error("Finish settings review or restart first")
        if self._calibration_review.get("state") == "applied":
            raise gcmd.error("Calibration already saved; restart required")
        self._calibration_review = {}
        try:
            if gcmd.get('UNIT', self.unit_name) != self.unit_name:
                raise ValueError('unknown CC1 unit')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            lane = gcmd.get('LANE')
            if lane not in unit.lanes:
                raise ValueError('unknown lane')
            samples = gcmd.get_int('SAMPLES', 3, minval=1, maxval=5)
            limit = gcmd.get_int('MAX_MM', None, minval=50, maxval=3000)
            # A measurement remains useful even without a writable local override.
            # Capture before motion, not after, so edits during measurement are stale.
            try:
                review = _bowden_review_snapshot(self.printer, unit.lanes[lane])
            except (OSError, ValueError, KeyError, AttributeError) as exc:
                review = None
                save_reason = str(exc)
            self._begin_calibration('bowden', unit)
            result = calibration_batch_preview(unit, lane, self.bowden_overshoot,
                                               bowden=True, samples=samples, limit=limit,
                                               progress=self._calibration_progress)
            measured = result[lane]
            if measured.get('state') == 'ready' and review is not None:
                try:
                    _bowden_review_bytes(self.printer, unit.lanes[lane], review, measured['proposed'])
                except (OSError, ValueError, KeyError, AttributeError) as exc:
                    measured.update(save_available=False, save_reason=str(exc))
                else:
                    review.update(state='ready', id=uuid.uuid4().hex, lane=lane,
                                  proposed=measured['proposed'], save_available=True,
                                  rows=measured.get('rows', []), spread=measured.get('spread'))
                    self._calibration_review = review
                    measured.update(save_available=True, id=review['id'], old=review['old'])
            else:
                measured.update(save_available=False, save_reason=(save_reason if review is None
                                else 'Inconsistent calibration samples'))
            if not measured.get('save_available'):
                self._calibration_review = dict(
                    state='measurement_only' if measured.get('state') == 'ready' else 'inconsistent',
                    lane=lane, rows=measured.get('rows', []), spread=measured.get('spread'),
                    proposed=measured.get('proposed'), save_available=False)
            gcmd.respond_info(json.dumps(result))
            self._calibration_activity.update(state='completed')
        except Exception as exc:
            self._calibration_review = {'state': 'failed'}
            if self._calibration_activity.get('state') == 'running':
                self._calibration_activity.update(state='failed', error=str(exc))
            raise gcmd.error('Bowden calibration: ' + str(exc)) from exc

    def cmd_bowden_apply_preview(self, gcmd):
        """Explicit offline confirmation. Not registered with Klipper."""
        review = self._calibration_review
        try:
            if (review.get('state') != 'ready' or gcmd.get('ID', '') != review.get('id')
                    or gcmd.get('UNIT', self.unit_name) != self.unit_name):
                raise ValueError('No matching calibration review')
            unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
            lane = unit.lanes[review['lane']]
            if unit._operation_active or unit.afc.function.is_printing(check_movement=True):
                raise ValueError('Calibration apply requires idle printer')
            ace = unit._ace
            serial = ace._serial if ace else None
            with unit._operation():
                if lane.name not in _calibration_present_lanes(unit, ace, serial):
                    raise ValueError('Calibrated lane no longer present')
                status = self.printer.lookup_object('configfile').get_status(unit.afc.reactor.monotonic())
                if status.get('save_config_pending'):
                    raise ValueError('Pending SAVE_CONFIG changes; resolve first')
                path, raw, updated = _bowden_review_bytes(self.printer, lane, review, review['proposed'])
                _calibration_check_path(unit, ace, serial)
                if raw != updated:
                    backup = _write_reviewed_config(path, raw, updated)
                    review.update(state='applied', backup=backup)
                    gcmd.respond_info('Calibration saved to printer.cfg; RESTART required. Backup: ' + backup)
                else:
                    self._calibration_review = {}
                    gcmd.respond_info('Calibration unchanged; no file written')
        except Exception as exc:
            raise gcmd.error('Calibration apply refused: ' + str(exc)) from exc

    def cmd_bowden_discard_preview(self, gcmd):
        if (self._calibration_review.get('state') != 'ready'
                or gcmd.get('ID', '') != self._calibration_review.get('id')
                or gcmd.get('UNIT', self.unit_name) != self.unit_name):
            raise gcmd.error('No matching calibration review')
        self._calibration_review = {}
        gcmd.respond_info('Calibration discarded; configuration unchanged')

    def cmd_eject_ack_preview(self, gcmd):
        """Reference notice acknowledgement; deliberately not registered yet."""
        from extras.AFC_respond import AFCprompt
        if gcmd.get('UNIT', self.unit_name) != self.unit_name:
            raise gcmd.error('Wrong ACE2 unit for eject notice')
        unit = self.printer.lookup_object('AFC_ACE2 ' + self.unit_name)
        prompt = getattr(unit, '_cc1_eject_prompt', None)
        if (not prompt or gcmd.get('ID', '') != prompt['id']
                or prompt['state'] not in ('verified', 'failed') or unit._operation_active):
            gcmd.respond_info('ACE eject notice not current or still awaiting sensor confirmation')
            return
        unit._cc1_eject_prompt = None
        AFCprompt(gcmd, unit.logger).p_end()

    def bind_previews(self, unit):
        """Explicit offline test entry; deliberately not called at startup."""
        bind_load_preview(unit, self.bowden_overshoot, self.sensor_approach_mm)
        bind_unload_preview(unit, self.sync_unload_mm)
        bind_eject_preview(unit)


def load_config(config):
    return CC1(config)


# Offline adaptive unload integration. No runtime binding from load_config.
# The native outer method retains cutter, quick pull, LEDs, AFC lane state,
# saving, post macro and its existing cleanup. No print monitoring is added.

def _cold_heater(unit, lane, extruder):
    """Only the verified native Kalico heater in the supported manual context.

    This is a transport helper; caller must separately establish manual command
    origin and successful cutter phase. No production binding yet.
    """
    heater = extruder.get_heater()
    if (unit.printer.is_shutdown() or unit.afc.function.in_print()
            or unit.afc.function.is_paused() or unit.afc.error_state
            or unit.afc.current != lane.name or lane.extruder_obj is not extruder
            or unit.afc.toolhead.get_extruder() is not unit.printer.lookup_object('extruder')
            or unit.afc.toolhead.get_extruder().get_heater() is not heater
            or heater.target_temp != 0 or heater.cold_extrude is not False
            or not math.isfinite(heater.min_extrude_temp) or heater.min_extrude_temp <= 0
            or not callable(getattr(heater, 'cmd_COLD_EXTRUDE', None))):
        raise ValueError('unsupported cold unload heater or context')
    return heater


def cold_retract_step_preview(unit, lane, extruder, heater, step, speed):
    """Reference 2.8.27: one drained negative E move, then restore protection."""
    if (not unit._operation_active or not 0 < step <= 5 or not 5 <= speed <= 10
            or _cold_heater(unit, lane, extruder) is not heater):
        raise ValueError('cold retract outside verified scope')
    unit.afc.toolhead.wait_moves()
    if _cold_heater(unit, lane, extruder) is not heater:
        raise ValueError('cold retract heater changed before movement')
    run = unit.afc.gcode.run_script_from_command
    try:
        run('COLD_EXTRUDE HEATER=extruder ENABLE=1')
        if heater.cold_extrude is not True or not heater.can_extrude or heater.target_temp != 0:
            raise ValueError('cold extrusion enable not confirmed')
        unit.afc.move_e_pos(-step, speed, 'CC1 adaptive unload', wait_tool=True)
    finally:
        try:
            run('COLD_EXTRUDE HEATER=extruder ENABLE=0')
            if heater.cold_extrude is not False:
                raise ValueError('cold extrusion disable not confirmed')
        except Exception as exc:
            unit.printer.invoke_shutdown('CC1 cold unload: extrusion protection not restored')
            raise RuntimeError('cold extrusion protection not restored') from exc


def _sync_unload_speed_max(unit):
    # Protocol speed is integer mm/s; respect the configured ACE ceiling.
    maximum = min(getattr(unit, 'max_feed_speed', ACE2_MAX_SPEED), ACE2_MAX_SPEED)
    # Respect the configured Kalico extrude-only velocity ceiling.
    get_extruder = getattr(unit.afc.toolhead, 'get_extruder', None)
    if callable(get_extruder):
        velocity = getattr(get_extruder(), 'max_e_velocity', None)
        if type(velocity) in (float, int) and math.isfinite(velocity):
            maximum = min(maximum, velocity)
    if not math.isfinite(maximum) or maximum < 5:
        raise ValueError('ACE speed ceiling below synchronized unload minimum')
    return min(50, int(maximum))


def _preconditions(unit, lane, extruder, limit, *, cold_heater=None, runout=False):
    hub = lane.hub_obj
    speed = extruder.tool_unload_speed

    def require(ok, reason):
        if not ok:
            raise ValueError('adaptive unload precondition: ' + reason)

    require(type(limit) is int and 50 <= limit <= 150, f'invalid sync search limit {limit!r}')
    require(hub and hub.switch_pin and not hub.is_virtual_pin(), 'physical hub sensor not configured')
    require(extruder.tool_start and extruder.tool_start != 'buffer' and not extruder.tool_end
            and extruder.tool_sensor_after_extruder <= 0, 'unsupported toolhead sensor configuration')
    # The native rollover has already selected a replacement and paused SD.
    # Its rollback assist / cutter can clear either sensor before our inner
    # transport starts. Check configuration and ownership, not occupancy here.
    h, t = hub.state, lane.get_toolhead_pre_sensor_state()
    if runout:
        require(cold_heater is None, 'runout requires heated unload')
        require(all(type(v) in (bool, int) and v in (0, 1) for v in (h, t)),
                f'unknown runout sensor state: hub={h!r}, toolhead={t!r}')
    else:
        require(h, f'hub sensor not occupied (hub={h!r}, toolhead={t!r}, runout=False)')
        require(t, f'toolhead sensor not occupied (hub={h!r}, toolhead={t!r}, runout=False)')
    require(math.isfinite(speed) and 5 <= speed <= _sync_unload_speed_max(unit) and speed == int(speed), f'unsupported tool unload speed {speed!r}')
    require(lane.extruder_obj is extruder and extruder.lane_loaded == lane.name,
            f'toolhead ownership mismatch: lane_loaded={extruder.lane_loaded!r}')
    # Native set_unloaded() can clear the lane flag without clearing the
    # extruder's actual ownership. Only a verified native runout permits it.
    require(lane.tool_loaded or (runout and _cc1_runout_unload(unit, lane)),
            f'{lane.name} tool_loaded={lane.tool_loaded!r}')
    require(math.isfinite(unit.retract_speed) and 0 < unit.retract_speed <= 100,
            f'unsupported ACE retract speed {unit.retract_speed!r}')
    require(lane.name in unit._slot_map, f'unknown ACE slot for {lane.name}')
    require(cold_heater is not None or extruder.get_heater().can_extrude, 'hotend cannot extrude')
    require(unit._ace and unit._ace.connected, 'ACE2 not connected')
    if cold_heater is not None:
        if _cold_heater(unit, lane, extruder) is not cold_heater:
            raise ValueError('cold unload heater changed')
        speed = min(speed, 10)
    park = hub.hub_clear_move_dis
    cap = max(hub.afc_bowden_length, hub.afc_unload_bowden_length) + extruder.tool_stn + park
    if not (math.isfinite(cap) and math.isfinite(park) and 0 < park < cap and limit + 32 < cap):
        raise ValueError('invalid CC1 retract geometry')
    return hub, int(speed), int(cap), int(park)


# dev6: transient reply loss recovery. Only explicitly selected normal free
# transport phases may replay a motion; no global monkeypatch of the driver.
_CC1_ACK_TIMEOUTS = (2., 3., 4., 5.)


def _cc1_comm_read(unit, ace, guard, method, params=None, *, exhausted_as_value=False,on_timeout=None):
    from extras.AFC_ACE2 import ACETimeoutError
    for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        guard()
        try:
            if method == 'get_status':
                result = ace.get_status(timeout=timeout)
            else:
                result = ace.send_command(method, params=params, timeout=timeout)
        except ACETimeoutError as exc:
            if on_timeout is not None:
                on_timeout()
            guard()
            if attempt == 3:
                # Do not let a surrounding settling loop multiply four retries.
                if exhausted_as_value:
                    raise ValueError(f'CC1 {method}: reply retries exhausted') from exc
                raise
            unit.logger.debug(f'CC1 communication: {method} timeout={timeout:g}s; '
                                f'next={_CC1_ACK_TIMEOUTS[attempt+1]:g}s', only_debug=True)
        else:
            guard()
            return result


def _cc1_free_ack(unit, slot, method, distance, rate, guard, path, baseline,
                  *, encoder_limit=None, sensor_referenced=True, other=None, allow_empty=False):
    """ACK recovery of one bounded, uncoupled movement.

    Return None on normal ACK (the existing caller supervises the move).
    Otherwise return (sensor_hit, motor_debit, encoder_credit, last_raw_row)
    after STOP + stable measurement, with no outstanding movement.
    `path` is local-only, returns True at the target, raises on unsafe path.
    All retries share the ORIGINAL finite motor/encoder envelope. A repeated
    per-command counter is not absolute proof of zero motion: debit its
    possible travel conservatively and never credit the old encoder value.
    No CMD76 or extra cyclic CMD6 while moving. No replay on device errors.
    """
    from extras.AFC_ACE2 import ACETimeoutError
    ace = unit._ace
    serial = ace._serial
    reactor = unit.afc.reactor
    now = reactor.monotonic
    forward = method == 'feed_filament'
    if method not in ('feed_filament', 'unwind_filament'):
        raise ValueError('unsupported CC1 communication motion')
    stop_method = 'stop_feed_filament' if forward else 'stop_unwind_filament'
    motion_state = 'feeding' if forward else 'rollback'
    distance = int(distance)
    rate = int(rate)
    encoder_limit = distance + 2 if encoder_limit is None else encoder_limit
    if distance <= 0 or rate <= 0 or not math.isfinite(encoder_limit) or encoder_limit <= 0:
        raise ValueError('invalid CC1 communication movement envelope')
    if serial is None:
        raise ValueError('no live ACE connection')

    def connection():
        if (unit._ace is not ace or not ace.connected or ace._serial is not serial
                or unit.printer.is_shutdown()):
            raise ValueError('CC1 communication connection changed')

    def safe():
        connection()
        guard()
        if set(unit._feed_assist_active) - ({other} if other is not None else set()) or unit._rollback_assist_active:
            raise ValueError('CC1 communication requires inactive assists')
        reached = path()
        if type(reached) not in (bool, int) or reached not in (0, 1):
            raise ValueError('unknown CC1 communication sensor state')
        return bool(reached)

    def status_motion(status, *, strict=True):
        slots = status.get('slots') if isinstance(status, dict) else None
        if (not isinstance(slots, list) or len(slots) != 4
                or any(not isinstance(s, dict) or s.get('index') != i
                       or s.get('status') not in ('ready', 'empty')
                       or s.get('slot_status') not in (('ready', motion_state) if i == slot else ('ready','assisting') if i == other else ('ready',))
                       for i, s in enumerate(slots))
                or (not allow_empty and slots[slot]['status'] != 'ready')
                or (other is None and status.get('feed_assist_count') != 0)):
            raise ValueError('CC1 communication unexpected ACE slot state')
        moving = slots[slot]['slot_status'] == motion_state
        if not moving and not _stationary_target(status, slot, other):
            if strict:
                raise ValueError('CC1 communication idle state not verified')
            return None  # a transitional heartbeat is not proof of idle
        return moving

    def status():
        return status_motion(_cc1_comm_read(unit, ace, connection, 'get_status'), strict=False)

    def confirmed_idle():
        if status() is not False:
            raise ValueError('CC1 communication motor not confirmed idle')

    def valid_row(row):
        if (not isinstance(row, dict)
                or any(type(row.get(k)) is not int for k in ('steps', 'length', 'decoder'))
                or row['steps'] < 0 or row['length'] < 0):
            raise ValueError('invalid CC1 communication encoder row')
        return dict(row)

    def settled():
        safe()
        last = None
        for _ in range(5):
            confirmed_idle()
            safe()
            result = _cc1_comm_read(unit, ace, safe, 'get_feed_info')
            sample = valid_row(result[FEED_INFO_KEY][slot])
            _remember_encoder_sample(unit, ace, serial, result)
            confirmed_idle()
            safe()
            if sample == last:
                return sample
            last = sample
            reactor.pause(now() + .1)
        raise ValueError('CC1 communication counters not stationary')

    def async_stop():
        # Even if the path guard failed, STOP the original connection only.
        if unit._ace is ace and ace.connected and ace._serial is serial:
            ace.send_command_async(stop_method, {'index': slot})

    def stop_confirm():
        _cc1_stop_verified(unit, ace, slot, stop_method, connection,
                           lambda: status() is False)

    before = valid_row(baseline) if baseline is not None else None
    motor = encoder = 0
    left = distance
    if safe():
        raise ValueError('CC1 communication target changed before start')
    # The caller already proved stationary and read a baseline. No additional
    # serial reads on the successful ACK path.
    for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        if left <= 0 or safe():
            raise ValueError('CC1 communication retry path or budget changed')
        sent = now()
        seen_stamp = sent
        observed = False
        idle_frames = 0
        edge = False
        fault = None

        def observe():
            nonlocal seen_stamp, observed, idle_frames
            hit = safe()
            stamp = getattr(unit, '_hw_status_time', None)
            if stamp is not None and stamp > seen_stamp:
                seen_stamp = stamp
                active = status_motion(getattr(unit, '_cached_hw_status', None), strict=False)
                if active is not None:
                    observed = observed or active
                    idle_frames = 0 if active else idle_frames + 1
                else:
                    idle_frames = 0
            return hit

        def monitor(eventtime):
            nonlocal edge, fault
            try:
                edge = observe()
                if not edge:
                    return eventtime + .05
            except Exception as exc:
                fault = exc
            async_stop()
            return reactor.NEVER

        timer = reactor.register_timer(monitor, now() + .05)
        lost = False
        try:
            params = {'index': slot, 'length': left, 'speed': rate}
            if not forward:
                params['mode'] = 'normal'
            ace.send_command(method, params, timeout=timeout)
        except ACETimeoutError:
            lost = True
        except Exception:
            async_stop()
            raise
        finally:
            reactor.unregister_timer(timer)
        try:
            if fault is not None:
                stop_confirm()
                raise fault
            # Preserve the fast ACK path. The original caller takes over
            # supervision immediately; do not make a late heartbeat from the
            # preceding phase an additional success criterion.
            if attempt == 0 and not lost and not edge and not (observed and idle_frames):
                if not safe():
                    return None
            edge = edge or observe()
            if lost:
                unit.logger.debug(f'CC1 communication: {method} ACK timeout={timeout:g}s; '
                                    'STOP and measure before any retry', only_debug=True)
            elif not edge:
                # We already recovered an ACK loss. Finish this remaining
                # finite leg without relying on the native waiter's departure
                # observation (it may have finished during ACK wait).
                deadline = sent + timeout + left / rate * 1.5 + 5.
                while not edge and now() < deadline:
                    edge = observe()
                    if observed and idle_frames >= 2:
                        break
                    if not edge:
                        reactor.pause(min(deadline, now() + .05))
            stop_confirm()
            if fault is not None:
                raise fault
            hit = safe()
            if edge and not hit:
                raise ValueError('CC1 communication sensor reoccupied after edge')
            sample = settled()
            if safe() != hit:
                raise ValueError('CC1 communication sensor changed while stopped')
            m = sample['length']
            e = sample['decoder'] if forward else -sample['decoder']
            if before is None:
                if hit and sensor_referenced:
                    return True, distance, 0, sample
                raise ValueError('CC1 communication lacks pre-move encoder baseline')
            if sample == before:
                # The last per-motion row can be unchanged either because the
                # command never ran or coincidentally ended on identical counts.
                # If motion was observed, no safe new distance can be inferred.
                if hit:
                    debit = left  # physical endpoint; no further move in this phase
                elif observed:
                    raise ValueError('CC1 communication observed motion but counters unchanged')
                elif not sensor_referenced and 0 <= m <= left + 2 and 0 <= e <= encoder_limit - encoder:
                    raise ValueError('CC1 communication ambiguous position without sensor reference')
                else:
                    debit = m if 0 <= m <= left + 2 else 0
                credit = 0
            else:
                if not (sample['steps'] > 0 and 0 <= m <= left + 2):
                    raise ValueError('CC1 communication invalid stopped motor travel')
                if hit and not (0 <= e <= encoder_limit - encoder):
                    e = 0  # sensor-referenced success, no invalid encoder credit
                if not 0 <= e <= encoder_limit - encoder:
                    raise ValueError('CC1 communication invalid stopped encoder travel')
                debit, credit = (left if m == 0 and e > 0 else m), e
            motor += debit
            encoder += credit
            unit.logger.debug(f'CC1 communication: {method} attempt={attempt+1}/4, '
                             f'motor_debit={motor}, encoder_credit={encoder}, sensor_hit={hit}', only_debug=True)
            if hit:
                return True, motor, encoder, sample
            if not lost:
                if sample == before or (debit <= 0 and credit <= 0):
                    raise ValueError('CC1 communication acknowledged retry has no fresh travel')
                return False, motor, encoder, sample
            if sample != before and ((m >= left - 2 and m > 0) or (m == 0 and e > 0)):
                # Entire finite request already executed despite lost ACK.
                return False, motor, encoder, sample
            # Bound ALL remaining commands by both motor and encoder envelopes.
            # Never grant extra distance on an uncertain or repeated counter.
            left = int(min(distance - motor, encoder_limit - encoder))
            if attempt == 3 or left <= 0:
                raise ValueError('CC1 communication motion retries or budget exhausted')
            before = sample
            unit.logger.debug(f'CC1 communication retry: {method} remaining={left} mm; '
                                f'ACK timeout={_CC1_ACK_TIMEOUTS[attempt+1]:g}s', only_debug=True)
        except Exception:
            async_stop()
            raise
    raise ValueError('CC1 communication recovery exhausted')



def _cc1_stop_verified(unit, ace, slot, method, guard, stationary):
    """Fault path only. ACK alone is not proof of a stopped drive."""
    from extras.AFC_ACE2 import ACETimeoutError
    reactor = unit.afc.reactor
    for timeout in _CC1_ACK_TIMEOUTS:
        guard()
        try:
            ace.send_command(method, {'index': slot}, timeout=timeout)
        except ACETimeoutError:
            unit.logger.debug(f'CC1 communication: {method} ACK timeout={timeout:g}s', only_debug=True)
        guard()
        reactor.pause(reactor.monotonic() + .3)
        if stationary():
            reactor.pause(reactor.monotonic() + .1)
            if stationary():
                guard()
                return
    raise ValueError('CC1 communication STOP not confirmed')


def _cc1_stationary_read(unit, ace, slot, guard, *, other=None, allow_empty=False):
    status = _status_read(unit, ace, guard)
    rows = status.get('slots', [])
    if (len(rows) != 4 or any(r.get('index') != i or r.get('status') not in ('ready','empty')
            or r.get('slot_status') not in (('ready','feeding','rollback') if i == slot else
                ('ready','assisting') if i == other else ('ready',)) for i,r in enumerate(rows))
            or (not allow_empty and rows[slot]['status'] != 'ready')):
        raise ValueError('CC1 communication unexpected slot or firmware state')
    return _stationary_target(status, slot, other)


def _cc1_boundary_connection(unit, ace, serial, guard, slot, *, allow_empty=False):
    """Reconnect only between completed phases, never rebind an active move.

    Fast path does not query the ACE. Native reconnect/heartbeat owns the link.
    On an actual loss, verify the same unit, path and two live idle frames.
    Callers discard old encoder baselines before a new motion.
    """
    guard()
    if _encoder_connection(unit,ace,serial):
        return serial
    if ace is None or unit._ace is not ace:
        raise ValueError('CC1 ACE connection identity changed')
    reactor=unit.afc.reactor
    deadline=reactor.monotonic()+sum(_CC1_ACK_TIMEOUTS)
    while not ace.connected or ace._serial is None:
        guard()
        if unit._ace is not ace or reactor.monotonic()>=deadline:
            raise ValueError('CC1 ACE connection not restored at stationary boundary')
        reactor.pause(min(deadline,reactor.monotonic()+.1))
    serial=ace._serial
    def check():
        guard()
        if not _encoder_connection(unit,ace,serial) or unit.printer.is_shutdown():
            raise ValueError('CC1 ACE connection changed during boundary validation')
    for i in range(2):
        if not _cc1_stationary_read(unit,ace,slot,check,allow_empty=allow_empty):
            raise ValueError('CC1 ACE stationary boundary not verified after reconnect')
        if i==0:
            reactor.pause(reactor.monotonic()+.1)
    check()
    unit.logger.debug('CC1 communication: reconnected at verified stationary boundary',only_debug=True)
    return serial


def _cc1_finish_after_wait(unit, ace, slot, method, guard, path, baseline,
                           distance, encoder_limit, *, other=None, allow_empty=False):
    """Only after a failed native waiter. No replay; prove the actual endpoint
    or a fresh directional stopped row for the existing caller to evaluate."""
    serial = ace._serial
    reactor = unit.afc.reactor
    def check():
        guard()
        if not _encoder_connection(unit, ace, serial) or unit._last_move_error is not None:
            raise ValueError('CC1 completion recovery lost connection or firmware error')
    def stationary():
        return _cc1_stationary_read(unit, ace, slot, check, other=other, allow_empty=allow_empty)
    _cc1_stop_verified(unit, ace, slot, method, check, stationary)
    hit = path()
    if hit:
        check()
        if path() and stationary():
            unit.logger.debug('CC1 communication: native waiter recovered by sensor', only_debug=True)
            return
        raise ValueError('CC1 completion sensor changed')
    if baseline is None:
        raise ValueError('CC1 completion recovery lacks motion baseline')
    def row():
        result = _status_read(unit, ace, check, encoder=True)
        rows = result.get(FEED_INFO_KEY)
        if not _valid_encoder_rows(rows):
            raise ValueError('CC1 completion recovery invalid encoder rows')
        return rows[slot]
    first = row()
    reactor.pause(reactor.monotonic() + .1)
    second = row()
    if not stationary() or path() or first != second or first == baseline:
        raise ValueError('CC1 completion recovery position ambiguous')
    m, e = second['length'], second['decoder']
    if method == 'stop_unwind_filament':
        e = -e
    if not _cc1_encoder_progress_valid(distance,m,e) or e > encoder_limit:
        raise ValueError('CC1 completion recovery travel outside envelope')
    unit.logger.debug(f'CC1 communication: native waiter recovered motor={m}, encoder={e}', only_debug=True)


def _cc1_coupled_retract_start(unit, ace, slot, distance, rate, guard, baseline, path, stop, mark_start):
    """No extruder motion before an ACK. After a verified STOP, retry an
    unchanged stopped row if no rollback was observed and the path remains
    occupied. Absolute baseline travel is not evidence of new movement."""
    from extras.AFC_ACE2 import ACETimeoutError
    reactor = unit.afc.reactor
    serial = ace._serial
    for i, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        guard()
        if i and not path():
            return None
        sent = reactor.monotonic()
        mark_start()
        try:
            ace.send_command('unwind_filament', {'index':slot,'length':distance,
                             'speed':rate,'mode':'normal'}, timeout=timeout)
        except ACETimeoutError:
            guard()
            observed = (getattr(unit,'_hw_status_time',0) or 0) > sent and any(
                r.get('index')==slot and r.get('slot_status')=='rollback'
                for r in (getattr(unit,'_cached_hw_status',None) or {}).get('slots',[]))
            stop()
            if not path():
                return None  # physical toolhead clearance; caller measures at rest
            if baseline is None:
                raise ValueError('CC1 coupled retract ACK lost without baseline')
            def row():
                guard()
                r = _status_read(unit, ace, guard, encoder=True).get(FEED_INFO_KEY)
                if not _valid_encoder_rows(r):
                    raise ValueError('invalid coupled retract counters')
                return r[slot]
            a = row()
            reactor.pause(reactor.monotonic()+.1)
            b = row()
            guard()
            if (not _encoder_connection(unit,ace,serial) or not path()
                    or not _cc1_stationary_read(unit,ace,slot,guard)
                    or observed or a != baseline or b != baseline
                    or i == len(_CC1_ACK_TIMEOUTS)-1):
                raise ValueError('CC1 coupled retract ACK lost; motion ambiguous or retries exhausted')
            unit.logger.debug('CC1 communication: coupled retract unchanged; retry', only_debug=True)
        else:
            guard()
            return sent
    raise ValueError('CC1 coupled retract ACK retries exhausted')


def _cc1_assist_start(unit, ace, slot, guard, *, rollback=False, allow_empty=False):
    """Reuse native assist semantics and ACKs; inspect live state only on a
    timeout/refusal or a previously unconfirmed start. No new periodic reads."""
    from extras.AFC_ACE2 import ACETimeoutError, ACESerialError
    method = 'start_rollback_assist' if rollback else 'start_feed_assist'
    target = 'rollback_assisting' if rollback else 'assisting'
    active = unit._rollback_assist_active if rollback else unit._feed_assist_active
    opposite = unit._feed_assist_active if rollback else unit._rollback_assist_active
    def check():
        guard()
        if opposite or active - {slot}:
            raise ValueError('CC1 assist ownership changed')
    def live():
        check()
        status = _status_read(unit, ace, check)
        rows = status.get('slots', [])
        if (len(rows) != 4 or any(r.get('index') != i or r.get('status') not in ('ready','empty')
                or r.get('slot_status') not in (('ready',target) if i == slot else ('ready',))
                for i,r in enumerate(rows)) or (not allow_empty and rows[slot]['status'] != 'ready')):
            raise ValueError('CC1 assist unexpected firmware or slot state')
        if rows[slot]['slot_status'] == target:
            marker = 'cc1_verified_rollback_assist' if rollback else INITIAL_STATUS_KEY
            if status.get(marker) is True:
                return True
            raise ValueError('CC1 assist state unverified')
        if _stationary_target(status, slot):
            return False
        if (all(r['slot_status']=='ready' for r in rows) and status.get(EJECT_LIVE_KEY) is True
                and status.get('feed_assist_count')==0):
            return None
        raise ValueError('CC1 assist idle not verified')
    def settled():
        for _ in range(4):
            state=live()
            if state is not None:
                return state
            unit.afc.reactor.pause(unit.afc.reactor.monotonic()+.1)
        raise ValueError('CC1 assist state did not settle')
    check()
    if slot in active:
        return
    unit._wait_for_ace_ready()  # native normal readiness behavior
    for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        check()
        try:
            ace.send_command(method, {'index':slot}, timeout=timeout)
        except ACETimeoutError:
            if settled():
                active.add(slot)
                unit.logger.debug('CC1 communication: assist start recovered by CMD6', only_debug=True)
                return
            if attempt == len(_CC1_ACK_TIMEOUTS)-1:
                raise
            unit.logger.debug('CC1 communication: assist start retry', only_debug=True)
        except ACESerialError as exc:
            # Native error_2 may mean already active. Never replay a firmware rejection.
            if re.search(r'(?:code=2\b|error_2\b|FORBIDDEN)',str(exc),re.I):
                if settled():
                    active.add(slot)
                    return
                if rollback and allow_empty:
                    status=_status_read(unit,ace,check)
                    if _stationary_target(status,slot) and status['slots'][slot]['status']=='empty':
                        # An exhausted slot may legitimately refuse rollback assist;
                        # preserve the native runout transport and its sensor checks.
                        return
            raise
        else:
            check()
            active.add(slot)
            return


def _cc1_start_load_assist(unit, lane, slot, guard):
    ace = unit._ace
    serial = ace._serial if ace is not None else None
    def check():
        guard()
        if (not _encoder_connection(unit,ace,serial) or not unit._operation_active
                or not lane.hub_obj.state or not lane.get_toolhead_pre_sensor_state()):
            raise ValueError('CC1 feed assist lost load context')
    unit._assist_suppressed.discard(slot)
    _cc1_assist_start(unit,ace,slot,check)


def _cc1_bind_unload_assist(unit):
    """Native prepare_unload catches failures. Latch only the owned unload's
    failure so the existing outer lane-error handler runs before quick pull."""
    original = unit._start_unload_assist
    def start(self, slot):
        self._cc1_unload_assist_failure = None
        lane = self.lanes.get(self.afc.current)
        if lane is None or self._get_slot(lane.name) != slot or not self._operation_active:
            return original(slot)
        ace = self._ace
        serial = ace._serial if ace is not None else None
        def check():
            if (not _encoder_connection(self,ace,serial) or self.printer.is_shutdown()
                    or not self._operation_active or self.afc.current != lane.name):
                raise ValueError('CC1 rollback assist lost unload context')
        try:
            check()
            if self._feed_assist_active or self._rollback_assist_active:
                _cc1_stop_unload_assist(self,ace,slot,check,allow_empty=_cc1_runout_unload(self,lane))
            _cc1_assist_start(self,ace,slot,check,rollback=True,
                              allow_empty=_cc1_runout_unload(self,lane))
        except Exception as exc:
            self._cc1_unload_assist_failure = (lane,exc)
            if _encoder_connection(self,ace,serial):
                try:
                    _cc1_stop_unload_assist(self,ace,slot,check,allow_empty=_cc1_runout_unload(self,lane))
                except Exception:
                    # Preserve possible ownership for native finish_unload cleanup.
                    self._rollback_assist_active.add(slot)
            # Native's prepare_unload handler otherwise merely logs and continues.
            self.logger.debug('CC1 rollback assist not confirmed: '+str(exc), only_debug=True)
    unit._start_unload_assist = MethodType(start,unit)


# dev6b: only the normal heated unload boundary after native tip forming.
def _cc1_stop_unload_assist(unit, ace, slot, guard, *, allow_empty=False):
    """Stop only the outgoing slot; no transport until two fresh idle replies."""
    from extras.AFC_ACE2 import ACETimeoutError
    reactor = unit.afc.reactor
    def check():
        guard()
        if (not unit._operation_active or type(slot) is not int or not 0 <= slot < 4
                or (unit._feed_assist_active | unit._rollback_assist_active) - {slot}):
            raise ValueError('CC1 assist STOP operation or ownership changed')

    def read():
        result = _cc1_comm_read(unit, ace, check, 'get_status', exhausted_as_value=True)
        check()
        slots = result.get('slots') if isinstance(result, dict) else None
        if (not isinstance(slots, list) or len(slots) != 4
                or any(not isinstance(s, dict) or type(s.get('index')) is not int
                       or s['index'] != i or s.get('status') not in ('ready', 'empty')
                       or (i != slot and s.get('slot_status') != 'ready')
                       for i, s in enumerate(slots))
                or (not allow_empty and slots[slot].get('status') != 'ready')
                or result.get('status') != 'ready'
                or type(result.get('feed_assist_count')) is not int
                or result['feed_assist_count'] < 0):
            raise ValueError('CC1 assist STOP unexpected CMD6 state')
        target = slots[slot].get('slot_status')
        if target == 'rollback_assisting':
            # Preserve ownership for native failure cleanup even if the
            # original start ACK was lost and native tracking was absent.
            unit._rollback_assist_active.add(slot)
            return 'active'
        if target == 'assisting':
            unit._feed_assist_active.add(slot)
            return 'active'
        if target != 'ready':
            raise ValueError('CC1 assist STOP unexpected target motion/error')
        if (result['feed_assist_count'] == 0
                and result.get('cc1_explicit_eject_status') is True
                and result.get('cc1_verified_eject_live_status') is True
                and result.get('cc1_explicit_initial_status') is True
                and result.get('cc1_initial_idle') is True):
            return 'idle'
        diag = result.get('cc1_initial_validation')
        if isinstance(diag, str) and diag.startswith('CMD6 busy or assist not confirmed stopped; CMD6='):
            return 'transition'
        raise ValueError('CC1 assist STOP unverified CMD6 state')

    def settled():
        consecutive = 0
        for i in range(4):
            if i:
                reactor.pause(reactor.monotonic() + .1)
            status = read()
            if status == 'active':
                return False
            consecutive = consecutive + 1 if status == 'idle' else 0
            if consecutive == 2:
                check()
                return True
        raise ValueError('CC1 assist STOP idle not confirmed')

    def complete():
        check()
        # Never clear bookkeeping on an ACK alone, or a cached status.
        unit._rollback_assist_active.discard(slot)
        unit._feed_assist_active.discard(slot)

    if settled():
        complete()
        return
    for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        check()
        try:
            ace.stop_feed_assist_sync(slot, timeout=timeout)
        except ACETimeoutError:
            check()
            unit.logger.debug(f'CC1 assist STOP slot {slot}: ACK timeout {timeout:g}s; verifying CMD6', only_debug=True)
        check()
        if settled():
            complete()
            if attempt:
                unit.logger.debug(f'CC1 assist STOP slot {slot}: confirmed idle after {attempt+1} attempts', only_debug=True)
            return
        if attempt + 1 < len(_CC1_ACK_TIMEOUTS):
            unit.logger.debug(f'CC1 assist STOP slot {slot}: still active; next timeout {_CC1_ACK_TIMEOUTS[attempt+1]:g}s', only_debug=True)
    raise ValueError('ACE2 assist stop not confirmed after four attempts')


# dev6c: a changed toolhead switch after a confirmed free Bowden feed is
# neither a new move nor a proof of arrival. Qualify it while stationary.
def _cc1_settle_bowden_sensor(unit, ace, slot, guard, sensor, reached, current,
                              first, second, previous, distance, encoder_limit):
    """Normal feed only; two live idle reads and a bounded local dwell."""
    reactor = unit.afc.reactor
    now = reactor.monotonic

    def check():
        guard()
        if (not unit._operation_active or unit._last_move_error is not None
                or type(slot) is not int or not 0 <= slot < 4):
            raise ValueError('CC1 Bowden sensor settling operation changed')

    def read_sensor():
        check()
        value = sensor()
        if type(value) not in (bool, int) or value not in (0, 1):
            raise ValueError('CC1 Bowden sensor settling unknown switch state')
        return bool(value)

    def verified_idle():
        check()
        # Only on the exceptional mismatch path. Existing read-only timeout
        # recovery applies, not another motor command or an async poll loop.
        status = _status_read(unit, ace, check)
        check()
        slots = status.get('slots') if isinstance(status, dict) else None
        if (not isinstance(slots, list) or len(slots) != 4
                or any(not isinstance(s, dict) or type(s.get('index')) is not int
                       or s['index'] != i or s.get('status') not in ('ready', 'empty')
                       or s.get('slot_status') != 'ready' for i, s in enumerate(slots))
                or slots[slot]['status'] != 'ready' or status.get('status') != 'ready'
                or type(status.get('feed_assist_count')) is not int
                or status['feed_assist_count'] != 0
                or status.get(EJECT_STATUS_KEY) is not True
                or status.get('cc1_verified_eject_live_status') is not True):
            raise ValueError('CC1 Bowden sensor settling idle not confirmed')

    check()
    if (type(reached) not in (bool, int) or reached not in (0, 1)
            or type(current) not in (bool, int) or current not in (0, 1)
            or bool(reached) == bool(current)):
        raise ValueError('CC1 Bowden sensor settling invalid transition')
    # Do not accept reported motor overtravel or a malformed row. The
    # settled physical endpoint does not require a fresh numeric distance.
    for r in (first, second):
        if r is not None and (not isinstance(r,dict)
                or any(type(r.get(k)) is not int for k in ('steps','length','decoder'))
                or not 0 <= r['length'] <= distance+10):
            raise ValueError('CC1 Bowden sensor settling invalid travel')
    verified_idle()
    last = read_sensor()
    start = stable_since = now()
    deadline = start + 1.5
    # Local Klipper switch only. No added serial traffic during the dwell.
    while True:
        t = now()
        value = read_sensor()
        if value != last:
            last, stable_since = value, t
        if t - stable_since >= .5 and t <= deadline:
            break
        if t >= deadline:
            raise ValueError('CC1 Bowden sensor did not stabilize')
        reactor.pause(min(deadline, t + .05))
    verified_idle()
    if read_sensor() != last:
        raise ValueError('CC1 Bowden sensor changed after settling')
    if not last and (first is None or first != second or previous is None
            or first == previous or not _cc1_encoder_progress_valid(
                distance, first['length'], first['decoder'])
            or first['decoder'] > encoder_limit):
        raise ValueError('CC1 Bowden sensor clear without confirmed encoder travel')
    unit.logger.info(f'CC1 Bowden sensor settled: slot {slot}, '
                     f'initial={bool(reached)}, observed={bool(current)}, final={last}, '
                     f"motor={first.get('length') if first else None}, encoder={first.get('decoder') if first else None}")
    return last


def _status_read(unit, ace, guard, *, encoder=False,on_timeout=None):
    """Stationary reads: bounded 2/3/4/5-second reply recovery."""
    return _cc1_comm_read(unit, ace, guard,
                          'get_feed_info' if encoder else 'get_status',on_timeout=on_timeout)


def _native_infinite_rollover(unit, lane):
    """Recognize the native CHANGE_TOOL branch, not an arbitrary empty slot.

    Single-tool CC1: AFC marks the replacement INFINITE_RUNOUT before
    CHANGE_TOOL, sets next_lane_load and pauses before the forced unload.
    The same context remains valid for the subsequent native LANE_UNLOAD.
    """
    from extras.AFC_lane import AFCLaneState
    afc = unit.afc
    if not afc.in_toolchange or afc.error_state:
        return False
    # AFC._perform_infinite_runout calls Kalico send_pause_command(),
    # NOT cmd_PAUSE. For virtual-SD printing that sets sd_paused and
    # pause_command_sent, without setting is_paused. The native toolchange
    # runs while the SD job is paused, even if print_stats is still settling.
    pr = getattr(afc.error, 'pause_resume', None)
    sd_paused = (getattr(pr, 'pause_command_sent', False) is True
                 and getattr(pr, 'sd_paused', False) is True)
    if not (sd_paused or afc.function.is_paused()):
        return False
    target = getattr(afc, 'next_lane_load', None)
    if not target or target == lane.name or getattr(lane, 'runout_lane', None) != target:
        return False
    replacement = afc.lanes.get(target)
    # AFC.current derives from extruder.lane_loaded, not lane.tool_loaded.
    # A native empty callback can reset the latter during the pause.
    # Retain exact ownership and the native replacement marker; do not
    # fabricate a loaded lane or relax ordinary unload checks.
    owner = lane.extruder_obj.lane_loaded
    owned = ((afc.current == lane.name and owner == lane.name)
             or (not lane.tool_loaded and afc.current is None and owner is None
                 and lane.status == AFCLaneState.EJECTING))
    return (owned and unit.lanes.get(lane.name) is lane and replacement is not None
            and replacement.status == AFCLaneState.INFINITE_RUNOUT
            and replacement.extruder_obj is lane.extruder_obj)


def _cc1_runout_paused(afc):
    pr = afc.error.pause_resume
    return ((getattr(pr, 'pause_command_sent', False) is True
             and getattr(pr, 'sd_paused', False) is True)
            or afc.function.is_paused())


def _cc1_runout_unload(unit, lane):
    """Native rollover OR the exact scoped native no-replacement runout.

    Never infer permission from a false tool_loaded flag or an empty slot.
    After successful transport, permit the native paused-runout eject only.
    """
    if _native_infinite_rollover(unit, lane):
        return True
    c = getattr(unit, '_cc1_runout_context', None)
    if not c or c['kind'] != 'pause' or c['lane'] is not lane:
        return False
    afc = unit.afc
    if (afc.error_state or afc.in_toolchange or afc.next_lane_load is not None
            or not afc.position_saved or not _cc1_runout_paused(afc)
            or lane.runout_lane is not None or unit.lanes.get(lane.name) is not lane
            or not _encoder_connection(unit, c['ace'], c['serial'])
            or unit.printer.is_shutdown() or afc.get_bypass_state()):
        return False
    owner = lane.extruder_obj.lane_loaded
    if afc.current == owner == lane.name and not c['transport_done']:
        return True
    from extras.AFC_lane import AFCLaneState
    return (c['transport_done'] and afc.current is None and owner is None
            and not lane.tool_loaded and lane.status == AFCLaneState.EJECTING)


def bind_runout_policy(unit):
    """Scope native runout calls; keep native change, mapping and resume.

    Only omit the native automatic full eject after proven unload of the
    exact outgoing lane. No movement or serial query is added. A completion
    event emits one non-blocking informational prompt for that print.
    """
    from extras.AFC_lane import AFCLaneState
    afc, printer = unit.afc, unit.printer
    original_eject = afc.LANE_UNLOAD
    original_temp = afc._check_extruder_temp
    def verify(method, digest):
        if hashlib.sha256(textwrap.dedent(inspect.getsource(method)).strip().encode()).hexdigest() != digest:
            raise ValueError('CC1 runout policy requires pinned native AFC source')
    verify(original_eject, 'f8fafc26bfcbcc2757a004c9fceef6c1995b03288c2932f66f64b8d67612c9bb')
    verify(original_temp, '97724b40dacae3d257ac063b1d7ca347f911b831bb74a8ac265ac07d0a33dba3')
    for lane in unit.lanes.values():
        verify(lane._perform_infinite_runout, '86b0cd853890516ca7f348f79e46e8e4cc7ebff37cb9fc700036217c4cef6401')
        verify(lane._perform_pause_runout, '089481de9a4ac899b897a21baaef405314dc9cfebf48d995224f1e5fd353a040')
    unit._cc1_runout_context = None
    deferred = unit._cc1_deferred_eject = set()
    stats = printer.lookup_object('print_stats')

    def begin(lane, kind, original, gcmd):
        # Only the supported one-tool, one-ACE physical-hub configuration.
        # All other native runout policy remains authoritative.
        active = unit._cc1_runout_context
        if active is not None and active['lane'] is lane:
            # Native slot callbacks can re-enter while SD is settling.
            # The first scoped runout already owns this lane.
            return None
        if (active is not None or afc.error_state or afc.in_toolchange
                or afc.next_lane_load is not None or afc.current != lane.name
                or lane.extruder_obj.lane_loaded != lane.name
                or not afc.function.is_printing() or afc.get_bypass_state()
                or printer.is_shutdown() or unit._operation_active
                or len(afc.tools) != 1 or len(afc.units) != 1
                or set(unit.lanes) != set(afc.lanes)
                or unit.lanes.get(lane.name) is not lane
                or lane.custom_unload_cmd or not lane.hub_obj or not lane.hub_obj.switch_pin
                or lane.hub_obj.is_virtual_pin() or lane.extruder_obj.is_standalone()):
            return original(gcmd=gcmd)
        replacement = afc.lanes.get(lane.runout_lane)
        if kind == 'infinite':
            if (replacement is None or replacement is lane
                    or unit.lanes.get(replacement.name) is not replacement
                    or replacement.extruder_obj is not lane.extruder_obj
                    or replacement.hub_obj is not lane.hub_obj):
                return original(gcmd=gcmd)
        elif (lane.runout_lane is not None or not unit.unload_on_runout
                or (lane.prep_state and lane.tool_loaded and not lane.auto_switch_triggered)):
            # Preserve the pre-existing toolhead-only break/jam policy when
            # the upstream slot is still present. No new runout detection.
            return original(gcmd=gcmd)
        ace = unit._ace
        serial = ace._serial if ace is not None else None
        if not _encoder_connection(unit, ace, serial):
            return original(gcmd=gcmd)
        heater = lane.extruder_obj.get_heater()
        c = dict(kind=kind, lane=lane, replacement=replacement, ace=ace,
                 serial=serial, heater=heater, temperature=heater.target_temp,
                 transport_done=False, parked=False, skipped=False)
        unit._cc1_runout_context = c
        try:
            return original(gcmd=gcmd)
        finally:
            unit._cc1_runout_context = None

    def wrap_runout(lane, kind, original):
        @wraps(original)
        def run(gcmd):
            return begin(lane, kind, original, gcmd)
        return run

    for lane in unit.lanes.values():
        lane._perform_infinite_runout = wrap_runout(lane, 'infinite', lane._perform_infinite_runout)
        lane._perform_pause_runout = wrap_runout(lane, 'pause', lane._perform_pause_runout)

    @wraps(original_temp)
    def temperature(cur_lane, no_wait=False):
        c = unit._cc1_runout_context
        if (c is None or c['lane'] is not cur_lane or not _cc1_runout_unload(unit, cur_lane)
                or c['transport_done']):
            return original_temp(cur_lane, no_wait=no_wait)
        heater = cur_lane.extruder_obj.get_heater()
        target = c['temperature']
        if (heater is not c['heater'] or not math.isfinite(target) or target <= 0
                or target < heater.min_extrude_temp):
            return original_temp(cur_lane, no_wait=no_wait)
        # The print target is already an accepted heater target. The removed
        # spool's material metadata may have been cleared by native AFC.
        # Reuse the existing heater wait, never assume cold extrusion is safe.
        afc.heater = heater
        if heater.target_temp != target:
            printer.lookup_object('heaters').set_temperature(heater, target)
        if heater.can_extrude:
            return False
        if not no_wait:
            afc._wait_for_temp_within_tolerance(heater, target, afc.temp_wait_tolerance*2)
            if not heater.can_extrude:
                raise ValueError('CC1 runout: hotend cannot extrude at saved print target')
        return True

    @wraps(original_eject)
    def eject(cur_lane, gcmd):
        c = unit._cc1_runout_context
        if c is None or c['lane'] is not cur_lane:
            return original_eject(cur_lane, gcmd=gcmd)
        # Both native runout routines invoke LANE_UNLOAD only after successful
        # TOOL_UNLOAD. Do not start a new movement on an uncertain path or a
        # replacement connection, even in the no-replacement pause branch.
        if (c['skipped'] or not c['transport_done'] or afc.error_state
                or not afc.position_saved or not _cc1_runout_paused(afc)
                or not _encoder_connection(unit, c['ace'], c['serial'])
                or printer.is_shutdown() or afc.get_bypass_state()
                or afc.current is not None or cur_lane.extruder_obj.lane_loaded is not None
                or cur_lane.tool_loaded or unit._operation_active
                or unit._feed_assist_active or unit._rollback_assist_active
                or any(type(v) not in (bool, int) or v != 0 for v in
                       (cur_lane.hub_obj.state, cur_lane.get_toolhead_pre_sensor_state()))
                or any(l.tool_loaded or l.extruder_obj.lane_loaded is not None
                       for l in unit.lanes.values())):
            raise ValueError('CC1 runout: eject boundary requires confirmed unload and free path')
        if c['kind'] == 'pause':
            if afc.in_toolchange or afc.next_lane_load is not None or cur_lane.runout_lane is not None:
                raise ValueError('CC1 paused runout eject context changed')
            return original_eject(cur_lane, gcmd=gcmd)
        replacement = c['replacement']
        if (not afc.in_toolchange or afc.next_lane_load != replacement.name
                or cur_lane.runout_lane != replacement.name
                or replacement.status != AFCLaneState.INFINITE_RUNOUT):
            raise ValueError('CC1 rollover: replacement context changed')
        c['skipped'] = True
        deferred.add(cur_lane.name)
        unit._hub_load_suppressed.add(cur_lane.name)
        unit.logger.info(f'CC1 infinite spool {cur_lane.name}: full eject deferred; '
                         f'path clear, park verified={c["parked"]}; continue replacement load')
        # Keep the actual loaded_to_hub state and native tool unload updates.
        # No eject LED, motor, wait, spool clearing or prompt here.
        return None

    afc._check_extruder_temp = temperature
    afc.LANE_UNLOAD = eject

    def discard(*args):
        deferred.clear()

    def completed(*args):
        if stats.get_status(afc.reactor.monotonic())['state'] != 'complete':
            return
        names = sorted(deferred)
        deferred.clear()
        if not names or printer.is_shutdown():
            return
        # No G-code command, transport, wait or acknowledgement gate. Event
        # occurs after the virtual SD file and PRINT_END have completed.
        unit.logger.info('CC1 print complete: deferred filament removal: '+', '.join(names))
        gcode = afc.gcode
        gcode.respond_raw('// action:prompt_begin ACE 2 Pro - Filamentwechsel erforderlich')
        gcode.respond_raw('// action:prompt_text Druck erfolgreich abgeschlossen.')
        for name in names:
            safe = name.replace('|', ' ').replace('\n', ' ').replace('\r', ' ')
            gcode.respond_raw(f'// action:prompt_text {safe}: Spulenwechsel erforderlich. Filamentrest prüfen und entladen.')
        gcode.respond_raw('// action:prompt_footer_button OK|RESPOND TYPE=command MSG=action:prompt_end|primary')
        gcode.respond_raw('// action:prompt_show')

    printer.register_event_handler('print_stats:complete_printing', completed)
    for event in ('print_stats:cancelled_printing', 'print_stats:error_printing', 'print_stats:reset'):
        printer.register_event_handler(event, discard)


def _retract_slot_state(status, slot, *, allow_empty=False):
    """Validate actual received status; a missing reply is not a motor error."""
    slots = status.get('slots') if isinstance(status, dict) else None
    if (not isinstance(slots, list) or len(slots) != 4
            or any(not isinstance(r, dict) or r.get('status') not in ('ready', 'empty') for r in slots)
            or (not allow_empty and slots[slot].get('status') != 'ready')
            or slots[slot].get('slot_status') not in ('ready', 'rollback')
            or any(i != slot and r.get('slot_status') != 'ready'
                   for i, r in enumerate(slots))):
        raise ValueError('unexpected ACE2 slot status')
    return slots[slot]['slot_status']


# Recovery is only entered after a verified stationary movement. All budgets
# count commanded motor travel, including reverse relief (not measured travel).
# dev6d: stationary manual park recovery. No change to motion tolerances.
class _CC1RecoveryMeasurementError(ValueError):
    def __init__(self, sample, expected=None):
        d, m, e = sample
        finite = all(math.isfinite(x) for x in sample)
        self.manual_park = (finite and d > 0 and 0 < m < d-10 and e >= 0
                            and (expected is None or d == expected))
        if not finite:
            message = 'non-finite recovery measurement'
        elif d <= 0 or (expected is not None and d != expected):
            message = 'invalid recovery request'
        elif m <= 0:
            message = 'no confirmed motor travel'
        elif m > d+10:
            message = 'motor overtravel'
        elif abs(m-d) > 10:
            message = 'incomplete motor travel'
        else:
            message = 'invalid encoder travel'
        if finite:
            deviation = f'; motor/encoder deviation {100*abs(m-e)/m:.1f}%' if m > 0 else ''
            message += f' ({m:g}/{d:g} mm motor, {e:g} mm encoder{deviation})'
        super().__init__(message + '. Check filament path.')


class _CC1ManualParkError(ValueError):
    manual_park = True


class _CC1ManualHandoffError(_CC1ManualParkError):
    """Exhausted coupled retract, with confirmed STOP and known occupied path."""


def _cc1_saved_position(afc):
    return (tuple(afc.last_toolhead_position), tuple(afc.last_gcode_position),
            tuple(afc.base_position), tuple(afc.homing_position), afc.speed,
            afc.speed_factor, afc.absolute_coord, afc.absolute_extrude,
            afc.extrude_factor)


def bind_manual_park_recovery(unit, raw_config):
    """Only a failed normal single-ACE2 CHANGE_TOOL can arm continuation.

    Return from the original gcode before accepting a new confirmation. Keep
    the native saved position, never re-run unload or cutter, and only resume
    the original virtual-SD job after native TOOL_LOAD has succeeded.
    """
    import uuid
    from extras.AFC_lane import AFCLaneState
    afc, printer = unit.afc, unit.printer
    gcode = afc.gcode
    sd = printer.lookup_object('virtual_sdcard', None)
    pr = printer.lookup_object('pause_resume')
    stats = printer.lookup_object('print_stats')
    original = afc.CHANGE_TOOL
    # The continuation relies on native error/position and unload/load semantics.
    # Refuse an unverified native revision at activation (fail closed).
    expected = ((original, '34b19b88cf1491c1934543c6f6254053d295382cd933cd82998d22f8a6e3b542'),
                (afc.TOOL_LOAD, '7ac6d90d1cf2ee05e6ba7762b1672cf575e24a747308de7e012984d0f8df693a'),
                (afc.TOOL_UNLOAD, 'ac02deb1bebde771b878814ce674e5b4a7152da3d6bfc3ea3264c3f34e8d3585'),
                (afc.error.cmd_AFC_RESUME, '731a691ba5a7b349eda3c6be81138edc10974e7393b54a48f5b53b11a663758a'))
    for native, digest in expected:
        if hashlib.sha256(textwrap.dedent(inspect.getsource(native)).strip().encode()).hexdigest() != digest:
            raise ValueError('CC1 manual park continuation requires pinned native AFC source')
    resume_macro = raw_config.get('gcode_macro resume', {}).get('gcode', '')
    cosmos_resume = ('M109 S{extruder_target_temp}' in resume_macro
                     and "printer['gcode_macro _global_var'].target_extruder" in resume_macro
                     and 'RESUME_BASE' in resume_macro)
    scope = pending = None
    guarded_handlers = {}
    manual_states = ('standby', 'complete', 'cancelled', 'error')

    def state():
        return stats.get_status(afc.reactor.monotonic())

    def manual_idle():
        return (state()['state'] in manual_states
                and ((sd is None and not pr.sd_paused)
                     or (sd is not None and sd.current_file is None and not sd.is_active())))

    def same_job(c, *, settled=True):
        if not c['printing']:
            return manual_idle()
        st = state()
        return (sd is not None and sd.current_file is c['file']
                and not c['file'].closed and st.get('filename') == c['filename']
                and st['state'] in ('printing','paused')
                and (not settled or (not sd.is_active() and st['state'] == 'paused'
                     and sd.file_position == c['next_pos'] and pr.sd_paused
                     and afc.function.is_paused())))

    def position_ok(c):
        return (afc.position_saved and afc.in_toolchange
                and _cc1_saved_position(afc) == c['position'])

    def known(v, value):
        return type(v) in (bool, int) and v == value

    def geometry(c):
        old, new = c['old'], c['new']
        return (len(afc.tools) == len(afc.units) == 1 and len(unit.lanes) == 4
                and unit.type == 'ACE2' and set(unit.lanes) == set(afc.lanes)
                and all(afc.lanes[n] is l for n,l in unit.lanes.items())
                and {unit._get_slot(n) for n in unit.lanes} == set(range(4))
                and old is not new and old.unit_obj is new.unit_obj is unit
                and afc.lanes.get(old.name) is old and afc.lanes.get(new.name) is new
                and all(l.extruder_obj is old.extruder_obj and l.hub_obj is old.hub_obj
                        for l in unit.lanes.values())
                and old.hub_obj is not None and old.hub_obj.switch_pin
                and not old.hub_obj.is_virtual_pin()
                and old.extruder_obj.tool_start not in (None, '', 'buffer', 'virtual')
                and not old.extruder_obj.tool_end
                and old.extruder_obj.tool_sensor_after_extruder == 0
                and not old.custom_unload_cmd and not new.custom_load_cmd
                and new.current_map == c['map']
                and old.hub_obj.hub_clear_move_dis == c['park']
                and all(l._afc_prep_done for l in (old,new)))

    def alive(c):
        return (_encoder_connection(unit, c['ace'], c['serial'])
                and not printer.is_shutdown() and afc.prep_done
                and not afc.get_bypass_state() and geometry(c))

    def guard(c, *, owned=False, parked=False):
        old, new = c['old'], c['new']
        if (pending is not c or not alive(c) or not same_job(c)
                or not position_ok(c) or afc.next_lane_load is not None
                or unit._operation_active != owned
                or unit._feed_assist_active or unit._rollback_assist_active
                or not afc.function.is_homed(for_move=True)):
            raise ValueError('recovery context, job, connection or motion state changed')
        if not c['printing'] and afc.function.is_paused():
            raise ValueError('manual pause not cleared')
        if (not old.prep_state or not new.prep_state or not new.load_state
                or new.status == AFCLaneState.INFINITE_RUNOUT):
            raise ValueError('outgoing/target filament not ready')
        if any(not known(l.get_toolhead_pre_sensor_state(), 0)
               or not known(l.hub_obj.state, 0) for l in unit.lanes.values()):
            raise ValueError('hub and toolhead must both be clear')
        if c.get('kind') == 'load' and not parked:
            if (not afc.error_state or afc.current_state != 'Error'
                    or afc.current is not None or old.extruder_obj.lane_loaded is not None
                    or afc.current_loading not in (None,new.name) or not old.loaded_to_hub
                    or new.status != AFCLaneState.ERROR
                    or any(l.tool_loaded for l in unit.lanes.values())):
                raise ValueError('failed load ownership changed')
        elif parked:
            if (afc.current is not None or old.extruder_obj.lane_loaded is not None
                    or afc.current_loading is not None or not old.loaded_to_hub
                    or any(l.tool_loaded for l in unit.lanes.values())):
                raise ValueError('parked ownership changed')
        elif (not afc.error_state or afc.current_state != 'Error'
              or afc.current != old.name or old.extruder_obj.lane_loaded != old.name
              or afc.current_loading not in (None, old.name)
              or not old.tool_loaded or old.status != AFCLaneState.ERROR
              or any(l is not old and l.tool_loaded for l in unit.lanes.values())):
            raise ValueError('failed lane ownership changed')

    def stationary(c, *, parked=False):
        ace = c['ace']
        oldslot, newslot = (unit._get_slot(c[k].name) for k in ('old','new'))
        for i in range(2):
            guard(c, owned=True, parked=parked)
            status = _status_read(unit,ace,lambda: guard(c,owned=True,parked=parked))
            guard(c, owned=True, parked=parked)
            rows = status.get('slots', [])
            if (len(rows) != 4 or status.get('status') != 'ready'
                    or status.get(EJECT_STATUS_KEY) is not True
                    or status.get(EJECT_LIVE_KEY) is not True
                    or type(status.get('feed_assist_count')) is not int
                    or status['feed_assist_count'] != 0
                    or any(r.get('index') != j or r.get('status') not in ('ready','empty')
                           or r.get('slot_status') != 'ready' for j,r in enumerate(rows))
                    or any(rows[j]['status'] != 'ready' for j in (oldslot,newslot))):
                raise ValueError('ACE idle and both inserted filaments not confirmed')
            mask = _eject_sensor_read(unit,ace,lambda: guard(c,owned=True,parked=parked)).get(SENSOR_MASK_KEY)
            guard(c, owned=True, parked=parked)
            if (type(mask) is not int or not 0 <= mask < 1<<17
                    or any(bool(mask & (1<<(4*j))) != (r['status']=='ready')
                           for j,r in enumerate(rows))):
                raise ValueError('ACE insert sensor state not confirmed')
            if i == 0:
                afc.reactor.pause(afc.reactor.monotonic()+.2)

    def popup(c, detail=None):
        emit = gcode.respond_raw
        emit('// action:prompt_end')
        emit('// action:prompt_begin ACE 2 Pro - Transportfehler')
        emit(f"// action:prompt_text {c['old'].name} -> {c['new'].name}: {c['message']}")
        emit('// action:prompt_text Filamentweg prüfen und wieder gängig machen. Auch auf Filamentreste achten. Keine Gewalt anwenden.')
        if c.get('handoff_occupied'):
            emit('// action:prompt_text Toolhead nach Rueckzug noch belegt. Filamentbruch oder Blockade pruefen; Reste im Bowden und Toolhead entfernen. Heisses Filament nur bei geeigneter Temperatur bewegen.')
        lane = c['new'] if c.get('kind') == 'load' else c['old']
        if c.get('kind') == 'load':
            emit('// action:prompt_text Alte Lane bereits geparkt. Nur die Ziel-Lane korrigieren. Kein erneutes Schneiden oder Entladen der alten Lane.')
        emit(f"// action:prompt_text {lane.name} manuell {c['park']:g} mm ACE-seitig vor den Hub-Sensor in Parkposition bringen. Hub, Toolhead und der gemeinsame Filamentweg müssen vollständig frei sein.")
        if detail:
            emit('// action:prompt_text ' + str(detail).replace('\n',' ').replace('|',' ')[:300])
        emit('// action:prompt_text OK nur bei persönlich gepruefter Parkposition. Danach wird automatisch geladen' + (' und der Druck fortgesetzt.' if c['printing'] else '.'))
        emit(f"// action:prompt_footer_button Später|CC_ACE_PARK_CONTINUE ID={c['id']} ACTION=LATER|secondary")
        emit(f"// action:prompt_footer_button OK|CC_ACE_PARK_CONTINUE ID={c['id']} ACTION=OK|primary")
        emit('// action:prompt_show')

    def pending_live():
        nonlocal pending
        if pending is None:
            return False
        c = pending
        if c['printing']:
            # Never release the normal RESUME guard merely because the saved
            # AFC position or pause flag was cleared by another command.
            if sd.current_file is c['file'] and not c['file'].closed:
                return True
        elif manual_idle() and (afc.position_saved or afc.error_state):
            return True
        pending = None
        return False

    def install_resume_guard():
        # PREP has already installed these native handlers when a failure
        # happens. Wrap the actual handlers (already parse extended params).
        for name in ('RESUME','AFC_RESUME'):
            handler = gcode.ready_gcode_handlers.get(name)
            if handler is None:
                raise ValueError('native resume handler unavailable')
            if guarded_handlers.get(name) is handler:
                continue
            def wrapped(gcmd, native=handler):
                if pending_live():
                    raise gcmd.error('ACE transport recovery pending; confirm recovery or cancel print')
                return native(gcmd)
            guarded_handlers[name] = wrapped
            gcode.ready_gcode_handlers[name] = wrapped

    def mark(lane, exc, ace, serial):
        c = scope
        if (c is None or not getattr(exc, 'manual_park', False)
                or c['old'] is not lane or c['ace'] is not ace or c['serial'] is not serial
                or not alive(c) or not unit._operation_active
                or afc.next_lane_load != c['new'].name or not afc.in_toolchange
                or not afc.position_saved
                or not any(known(lane.hub_obj.state,v) for v in (0,1))
                or unit._feed_assist_active or unit._rollback_assist_active):
            return
        # Only the dedicated, verified coupled-handoff failure can arm a
        # popup while the toolhead is occupied. Confirmation still requires
        # both physical switches to be clear (guard/stationary unchanged).
        t = lane.get_toolhead_pre_sensor_state()
        handoff = isinstance(exc, _CC1ManualHandoffError)
        if not (known(t,0) or (handoff and known(t,1))):
            return
        c['handoff_occupied'] = handoff
        # Measurement exception is emitted only after the existing verified
        # stationary path, not on a missing ACK, invalid signs or unknown STOP.
        c['position'] = _cc1_saved_position(afc)
        c['message'] = str(exc)
        c['armed'] = True

    def load_context(lane):
        c = scope if scope is not None else pending
        if (c is None or c['new'] is not lane or not alive(c)
                or (scope is None and c['phase'] != 'loading')
                or not same_job(c,settled=False) or not unit._operation_active
                or afc.next_lane_load != lane.name or not afc.in_toolchange
                or not afc.position_saved or afc.current is not None
                or lane.extruder_obj.lane_loaded is not None
                or afc.current_loading != lane.name or not c['old'].loaded_to_hub
                or any(l.tool_loaded for l in unit.lanes.values())
                or unit._feed_assist_active or unit._rollback_assist_active):
            return None
        return c

    def normal_load(lane):
        return load_context(lane) is not None

    def mark_load(lane,phase,message):
        c=load_context(lane)
        if (c is None or phase not in ('hub','bowden')
                or unit._last_move_error is not None
                or not known(lane.get_toolhead_pre_sensor_state(),0)
                or not known(lane.hub_obj.state,1 if phase=='bowden' else 0)):
            return
        if scope is None and not position_ok(c):
            return
        c['position']=_cc1_saved_position(afc)
        c['message']=(phase+': '+str(message)).replace('\n',' ').replace('|',' ')[:300]
        c['kind']='load'
        c['handoff_occupied']=False
        c['armed']=True

    def change(cur_lane, purge_length=None, restore_pos=True, new_extruder_temp=None, *, gcmd):
        nonlocal scope, pending
        new = cur_lane
        if pending_live():
            raise gcmd.error('ACE transport recovery pending; use CC_ACE_PARK_RECOVERY or cancel/reset')
        if scope is not None:
            return original(new, purge_length, restore_pos, new_extruder_temp, gcmd=gcmd)
        old = afc.lanes.get(afc.current)
        st = state()
        printing = (sd is not None and sd.current_file is not None and sd.is_active()
                    and sd.cmd_from_sd and st['state']=='printing')
        manual = manual_idle() and not afc.function.is_paused() and not afc.error_state
        initial_manual_temp = afc.toolhead.get_extruder().get_heater().target_temp if manual else None
        c = None
        if (old is not None and new is not None and old is not new and (printing or manual)
                and not afc.function.is_paused() and not afc.error_state
                and not afc.position_saved and not afc.in_toolchange and not unit._operation_active
                and (not printing or (cosmos_resume and afc.error.AFC_RENAME_RESUME_NAME in gcode.ready_gcode_handlers))
                and old.hub_obj is not None
                and new.status != AFCLaneState.INFINITE_RUNOUT and restore_pos is True
                and not _native_infinite_rollover(unit,old)):
            ace = unit._ace
            if ace is not None and ace._serial is not None:
                heater = afc.toolhead.get_extruder().get_heater()
                c = dict(old=old,new=new,ace=ace,serial=ace._serial,printing=printing,
                         file=sd.current_file if printing else None,filename=st.get('filename'),
                         next_pos=sd.get_file_position() if printing else None,
                         purge=purge_length,new_temp=new_extruder_temp,initial_temp=heater.target_temp,
                         park=old.hub_obj.hub_clear_move_dis,map=new.current_map,
                         id=uuid.uuid4().hex.upper(),armed=False,phase='waiting',kind='park')
                if not alive(c):
                    c = None
        scope = c
        try:
            return original(new, purge_length, restore_pos, new_extruder_temp, gcmd=gcmd)
        finally:
            scope = None
            # Native CHANGE_TOOL has returned and cleared next_lane_load.
            # A false pause outside a job must not lock the existing park UI.
            if (manual and manual_idle() and afc.error_state and not unit._operation_active
                    and not printer.is_shutdown() and not pr.sd_paused and afc.function.is_paused()):
                try:
                    afc.run_script('CLEAR_PAUSE', gcmd=gcmd)
                    afc.run_script(f'SET_IDLE_TIMEOUT TIMEOUT={afc.error.idle_timeout_val:g}', gcmd=gcmd)
                    if afc.restore_extruder_temp_on_load_or_unload:
                        afc.run_script(f'M104 S{initial_manual_temp:g}', gcmd=gcmd)
                except Exception as pause_exc:
                    unit.logger.warning('CC1 manual pause cleanup failed: '+str(pause_exc))
            if (c is not None and c['armed'] and alive(c) and same_job(c,settled=False)
                    and position_ok(c) and afc.error_state and not unit._operation_active
                    and afc.next_lane_load is None and (not printing or afc.function.is_paused())):
                pending = c
                install_resume_guard()
                popup(c)

    def load_temperature(c):
        # Preserve the interrupted print's target, not the pause standby temp.
        # For a manual change with no explicit temperature use native policy.
        if c['new_temp'] is not None:
            value = c['new_temp']
        elif not c['printing']:
            return None
        elif afc.print_tool_temperatures and not afc.disable_print_temp_check:
            index = int(str(c['map']).lstrip('T'))
            if index < 0:
                raise ValueError('invalid original tool map')
            value = afc.print_tool_temperatures[index]
            if value is None:
                value = c['initial_temp']
        else:
            value = c['initial_temp']
        heater = afc.toolhead.get_extruder().get_heater()
        if (not isinstance(value,(int,float)) or not math.isfinite(value)
                or value <= 0 or value < heater.min_extrude_temp):
            raise ValueError('original load temperature not confirmed')
        return value

    def confirm(gcmd):
        nonlocal pending
        if not pending_live() or gcmd.get('ID','') != pending['id']:
            raise gcmd.error('ACE transport recovery token expired')
        c = pending
        action = gcmd.get('ACTION','').upper()
        if action == 'LATER':
            gcode.respond_raw('// action:prompt_end')
            return
        if action != 'OK' or c['phase'] != 'waiting':
            raise gcmd.error('ACE transport recovery not available; cancel/reset or inspect failure')
        old,new = c['old'],c['new']
        try:
            guard(c)
            afc.toolhead.wait_moves()
            guard(c)
            if afc.verify_macro_positions():
                raise ValueError('macro positions not verified')
            target_temp = load_temperature(c)
            with unit._operation():
                stationary(c)
                guard(c,owned=True)
                # Irreversible logical handoff; consume confirmation before
                # mutation. No second OK or repeat of cutter/park movement.
                c['phase']='committing'
                if c.get('kind') == 'load':
                    # No old unload or cutter: native unload already committed.
                    # User confirms physical park; native sensor cannot measure it.
                    new.tool_loaded=False
                    afc.current_loading=None
                    new.status=AFCLaneState.LOADED
                    unit._set_hub_state(new,False)
                    new.loaded_to_hub=True
                    unit._hub_load_suppressed.add(new.name)
                    afc.save_vars()
                else:
                    slot = unit._get_slot(old.name)
                    unit._assist_suppressed.add(slot)
                    old.unsync_to_extruder(update_current=False,gcmd=gcmd)
                    if old.buffer_obj is not None:
                        old.buffer_obj.disable_buffer()
                    old.espooler.disable_timer()
                    old.reactor.update_timer(old.cb_update_weight, old.reactor.NEVER)
                    old.past_extruder_position = -1
                    old.save_counter = -1
                    guard(c,owned=True)
                    old.tool_loaded = False
                    old.extruder_obj.lane_loaded = None
                    afc.current_loading = None
                    old.status = AFCLaneState.LOADED
                    unit._set_hub_state(old,False)
                    old.loaded_to_hub = True
                    unit._hub_load_suppressed.add(old.name)
                    afc.save_vars()
                    afc.spool.set_active_spool(None)
                    unit.lane_tool_unloaded(old,gcmd=gcmd)
                stationary(c,parked=True)
            gcode.respond_raw('// action:prompt_end')
            guard(c,parked=True)
            if c.get('kind') != 'load' and afc.post_unload_macro is not None:
                afc.run_script(afc.post_unload_macro,gcmd=gcmd)
                afc.toolhead.wait_moves()
                guard(c,parked=True)
            # Keep AFC's original position; RESET_FAILURE would discard it.
            afc.error.set_error_state(False)
            afc.error.pause=False
            afc.next_lane_load=new.name
            c['phase']='loading'
            c['armed']=False
            original_check = afc._check_extruder_temp
            def heat(lane,no_wait=False):
                if lane is not new:
                    raise ValueError('unexpected recovery heating lane')
                if target_temp is None:
                    return original_check(lane,no_wait=no_wait)
                # Explicit original print/command target instead of native
                # paused-job material fallback. Native M109 enforces limits.
                afc.run_script(f'M109 S{target_temp:g}',gcmd=gcmd)
                return True
            try:
                if target_temp is not None:
                    afc._check_extruder_temp=heat
                success=afc.TOOL_LOAD(new,c['purge'],set_start_time=False,gcmd=gcmd)
            finally:
                afc._check_extruder_temp=original_check
                afc.next_lane_load=None
            afc.toolhead.wait_moves()
            if (not success or afc.error_state or not alive(c) or not same_job(c)
                    or not position_ok(c) or afc.current != new.name
                    or new.extruder_obj.lane_loaded != new.name or not new.tool_loaded
                    or any(l is not new and l.tool_loaded for l in unit.lanes.values())
                    or not known(new.hub_obj.state,1)
                    or not known(new.get_toolhead_pre_sensor_state(),1)
                    or unit._operation_active or unit._rollback_assist_active):
                raise ValueError('target lane load not confirmed; no resume')
            # Successful native load includes purge/kick/wipe and post-load.
            # Check fresh ACE target assist before releasing the RESUME guard.
            slot=unit._get_slot(new.name)
            def guard_loaded_recovery(c):
                if not alive(c) or not same_job(c) or not position_ok(c) or afc.current != new.name or not new.tool_loaded:
                    raise ValueError('loaded recovery context changed')
            status=_status_read(unit,c['ace'],lambda: guard_loaded_recovery(c))
            rows=status.get('slots',[])
            if (not alive(c) or not same_job(c) or not position_ok(c)
                    or len(rows)!=4 or unit._feed_assist_active != {slot}
                    or status.get('status') not in ('ready','busy')
                    or status.get('cc1_explicit_initial_status') is not True
                    or type(status.get('feed_assist_count')) is not int
                    or status['feed_assist_count'] < 0
                    or any(r.get('index')!=i or r.get('status') not in ('ready','empty')
                           or r.get('slot_status')!=('assisting' if i==slot else 'ready')
                           for i,r in enumerate(rows)) or rows[slot]['status']!='ready'):
                raise ValueError('target feed assist not confirmed; no resume')
            if c['printing']:
                c['phase']='resuming'
                # Native AFC_RESUME invokes RESUME_BASE before restoring the
                # AFC position. Defer just the virtual-SD dispatch until that
                # restore has returned successfully; never stream on failure.
                native_resume = sd.do_resume
                requested = False
                def defer_resume():
                    nonlocal requested
                    if requested or not same_job(c,settled=False) or sd.is_active():
                        raise ValueError('unexpected virtual SD resume request')
                    requested = True
                macro = printer.lookup_object('gcode_macro _global_var')
                original_macro_temp = macro.variables['target_extruder']
                if (not isinstance(original_macro_temp,(int,float))
                        or not math.isfinite(original_macro_temp)):
                    raise ValueError('COSMOS original resume temperature unavailable')
                had = 'do_resume' in vars(sd)
                prior = vars(sd).get('do_resume')
                sd.do_resume = defer_resume
                pending=None
                try:
                    afc.run_script(f'SET_GCODE_VARIABLE MACRO=_global_var VARIABLE=target_extruder VALUE={target_temp:g}',gcmd=gcmd)
                    afc.run_script('RESUME',gcmd=gcmd)
                    afc.toolhead.wait_moves()
                    if (not requested or afc.function.is_paused() or afc.position_saved
                            or afc.error_state or afc.in_toolchange or not alive(c)
                            or not same_job(c,settled=False) or sd.is_active()
                            or sd.file_position != c['next_pos'] or pr.sd_paused
                            or afc.current != new.name or not new.tool_loaded
                            or not known(new.hub_obj.state,1)
                            or not known(new.get_toolhead_pre_sensor_state(),1)):
                        raise ValueError('native resume did not complete; SD not restarted')
                    afc.run_script(f'SET_GCODE_VARIABLE MACRO=_global_var VARIABLE=target_extruder VALUE={original_macro_temp:g}',gcmd=gcmd)
                except Exception:
                    pending=c
                    if same_job(c,settled=False) and not sd.is_active():
                        pr.sd_paused = pr.is_paused = pr.pause_command_sent = True
                    raise
                finally:
                    macro.variables['target_extruder'] = original_macro_temp
                    if had:
                        sd.do_resume=prior
                    else:
                        del sd.do_resume
                # The outer gcode still owns the mutex. No file dispatch until
                # after the final validation and successful native restore.
                if not same_job(c,settled=False) or sd.is_active():
                    pending=c
                    raise ValueError('original SD job changed before restart')
                native_resume()
            else:
                afc.restore_pos()
                afc.in_toolchange=False
                pending=None
                if afc.restore_extruder_temp_on_load_or_unload and c['new_temp'] is None:
                    afc.run_script(f"M104 S{c['initial_temp']:g}",gcmd=gcmd)
            try:
                if new.extruder_obj.estats._stats_ready:
                    new.extruder_obj.estats.increase_toolcount_change()
            except Exception as stats_exc:
                unit.logger.warning('CC1 recovery statistics update failed: '+str(stats_exc))
            unit.logger.info(f'CC1 transport recovery completed: {old.name} -> {new.name}')
        except Exception as exc:
            if (c['phase']=='loading' and c['armed'] and c.get('kind')=='load'
                    and alive(c) and same_job(c) and position_ok(c)
                    and afc.error_state and not unit._operation_active
                    and afc.next_lane_load is None and afc.current is None
                    and new.extruder_obj.lane_loaded is None and old.loaded_to_hub
                    and new.status==AFCLaneState.ERROR
                    and not any(l.tool_loaded for l in unit.lanes.values())
                    and not unit._feed_assist_active and not unit._rollback_assist_active):
                c['phase']='waiting'
                c['id']=uuid.uuid4().hex.upper()
                c['armed']=False
                pending=c
                popup(c,exc)
            elif c['phase']=='waiting':
                # No mutation or new motion happened. Correct the path, retry OK.
                popup(c,exc)
                gcmd.respond_info('ACE park recovery: '+str(exc))
            else:
                # A failed load cannot replay the unload or confirmation. Keep
                # RESUME blocked for this SD job until actual cancellation.
                c['phase']='failed'
                pending=c
                afc.in_toolchange=True
                afc.error.set_error_state(True)
                unit.logger.error('CC1 manual park continuation failed: '+str(exc))
                gcode.respond_raw('// action:prompt_end')
                gcode.respond_raw('// action:prompt_begin ACE 2 Pro - Recovery fehlgeschlagen')
                gcode.respond_raw('// action:prompt_text '+str(exc).replace('\n',' ').replace('|',' ')[:300])
                gcode.respond_raw('// action:prompt_text Kein automatischer Neustart. Druckauftrag abbrechen oder bei manuellem Wechsel den Filamentweg prüfen und Parkposition zurücksetzen.')
                gcode.respond_raw(f"// action:prompt_footer_button Schließen|CC_ACE_PARK_CONTINUE ID={c['id']} ACTION=LATER|secondary")
                gcode.respond_raw('// action:prompt_show')

    def reopen(gcmd):
        if not pending_live() or pending['phase']!='waiting':
            raise gcmd.error('No pending ACE transport recovery confirmation')
        popup(pending)

    gcode.register_command('CC_ACE_PARK_CONTINUE',confirm,desc='Confirm manual park and complete interrupted toolchange')
    try:
        gcode.register_command('CC_ACE_PARK_RECOVERY',reopen,desc='Reopen pending manual park confirmation')
    except Exception:
        gcode.register_command('CC_ACE_PARK_CONTINUE',None)
        raise
    try:
        gcode.register_command('CC_ACE_LOAD_RECOVERY',reopen,desc='Reopen pending ACE transport recovery')
    except Exception:
        gcode.register_command('CC_ACE_PARK_RECOVERY',None)
        gcode.register_command('CC_ACE_PARK_CONTINUE',None)
        raise
    afc.CHANGE_TOOL=change
    unit._cc1_park_failure=mark
    unit._cc1_load_failure=mark_load
    unit._cc1_normal_load=normal_load


# dev6f: only ordinary, identified toolchanges on the free Bowden path.
def _cc1_bowden_recovery(unit, target, samples, move, relief, *, extra=300):
    """Return (hit, used, diagnosis); all motion callbacks prove stopped state.

    move(distance, encoder_remaining, slow) preserves the existing sensor and
    motor envelope checks. No extra reads during a movement. No automatic
    recovery after an exception or an ambiguous measurement.
    """
    if not math.isfinite(target) or target <= 0 or not 0 <= extra <= 300 or not samples:
        raise ValueError('invalid CC1 Bowden recovery envelope')
    def checked(sample, expected=None):
        if sample is None or len(sample) != 3:
            raise ValueError('missing CC1 Bowden recovery measurement')
        d,m,e = sample
        if (not all(math.isfinite(x) for x in sample) or d <= 0
                or not _cc1_encoder_progress_valid(d,m,e)
                or (expected is not None and d!=expected)):
            raise ValueError('invalid CC1 Bowden recovery measurement')
        return e
    def diagnosis(sample):
        _,m,e=sample
        return (f'{_cc1_slip_level(sample)}: motor={m:g} mm, encoder={e:g} mm, '
                + (f'deviation={100*max(0,1-e/m):.1f}%' if m>0 else 'motor counter zero'))
    position=sum(checked(s) for s in samples)
    last=samples[-1]
    used=0
    relieved=False
    reactor=unit.afc.reactor
    deadline=reactor.monotonic()+60.
    for s in samples:
        if _cc1_slip_level(s) in ('strong','massive','stall','unknown'):
            unit.logger.info('CC1 Bowden deviation: '+diagnosis(s))
    for _ in range(6):
        remaining=target-position
        if remaining<1 or reactor.monotonic()>=deadline:
            break
        kind=_cc1_slip_level(last)
        reverse=0
        test=kind == 'stall' or (kind == 'massive' and last[1] >= 20)
        if test:
            # Never repeat a relief or use it near the upstream reference.
            # Reserve enough distance for a test with positive net progress.
            if relieved or relief is None or position<30 or extra-used<45:
                break
            used+=15
            reverse=relief()
            if not math.isfinite(reverse) or not 5<=reverse<=17:
                raise ValueError('CC1 recovery reverse travel unconfirmed')
            position-=reverse
            relieved=True
            remaining=target-position
            if reactor.monotonic()>=deadline:
                break
        cap=_cc1_slip_cap(kind)
        distance=int(min(cap,remaining,extra-used))
        if distance<1:
            break
        used+=distance
        unit.logger.info(f'CC1 adaptive Bowden recovery: {kind}, request={distance} mm, '
                         f'encoder_remaining={remaining:.1f} mm, motor_budget={extra-used} mm')
        hit,sample=move(distance,remaining,kind in ('strong','massive','stall'))
        if hit:
            return True,used,None
        e=checked(sample,distance)
        if e>remaining+10:
            raise ValueError('CC1 recovery encoder outside physical envelope')
        position+=e
        last=sample
        if test:
            _,m,_=sample
            unit.logger.info('CC1 Bowden test: '+diagnosis(sample))
            if (m>0 and e<.5*m) or e<=reverse:
                return False,used,'test transport insufficient; '+diagnosis(last)
    return False,used,'bounded Bowden recovery stopped; '+diagnosis(last)


def _cc1_note_load_failure(unit,lane,phase,message):
    """Only a deliberate exhaustion of verified free motion reaches here."""
    mark=getattr(unit,'_cc1_load_failure',None)
    if mark is not None:
        try:
            mark(lane,phase,message)
        except Exception as exc:
            unit.logger.warning('CC1 load recovery context not captured: '+str(exc))


# dev6f3: a stopped, fresh, directional row can credit encoder travel even
# when the motor counter is shorter than requested. Caller proves freshness,
# lane, direction, sensor envelope and stationary state. This is not a
# freshness or communication-retry test. Preserve the upper motor ceiling.
def _cc1_encoder_progress_valid(request, motor, encoder):
    return (all(math.isfinite(x) for x in (request,motor,encoder))
            and request > 0 and 0 <= motor <= request+10 and encoder >= 0
            and (motor > 0 or encoder > 0))


# dev6f4: common stopped transport classification. Callers validate the
# direction, freshness, sensor/path, upper motor limit and encoder envelope.
# The level is advisory; it does not itself establish a safe motion or fault.
def _cc1_slip_level(sample):
    _, m, e = sample
    if e < 2:
        return 'stall'
    if m == 0:
        return 'unknown'
    # On a short leg allow one mm quantization and two mm modest deviation.
    # Do not let the short-leg rule conceal severe relative slip.
    if m < 20:
        if m-e <= 1:
            return 'normal'
        if m-e <= 2:
            return 'elevated'
    if e/m < .2:
        return 'massive'
    if e/m < .5:
        return 'strong'
    if e/m < .8:
        return 'elevated'
    return 'normal'


def _cc1_slip_cap(kind):
    # Unknown motor counter is not evidence of slip. Encoder still counts.
    return 30 if kind in ('massive', 'stall') else 60 if kind == 'strong' else 150


def _cc1_recovery(unit, target, samples, move, *, extra=300, relief=None, tolerance=0):
    """Return (success, extra commanded motor mm). No retry on exceptions.

    move(distance, remaining) returns (sensor_hit, (request, motor, encoder)).
    A successful sensor edge must already have a confirmed stationary motor.
    relief() returns measured reverse travel after a verified 15 mm command.
    """
    if not math.isfinite(target) or target <= 0 or not 0 <= extra <= 300:
        raise ValueError('invalid CC1 recovery budget')
    def checked(sample, expected=None):
        if sample is None or len(sample) != 3:
            raise ValueError('missing CC1 recovery measurement')
        d, m, e = sample
        if (not all(math.isfinite(x) for x in sample) or d <= 0
                or not _cc1_encoder_progress_valid(d,m,e)
                or (expected is not None and d != expected)):
            raise _CC1RecoveryMeasurementError(sample, expected)
        return e
    if not samples:
        raise ValueError('CC1 recovery requires measured initial movement')
    position = sum(checked(s) for s in samples)
    last = samples[-1]
    used = 0
    relieved = False
    reactor = unit.afc.reactor
    deadline = reactor.monotonic() + 60.
    for _ in range(6):
        remaining = target - position
        if tolerance and abs(remaining) <= tolerance:
            return True, used
        if remaining < 1 or reactor.monotonic() >= deadline:
            break
        kind = _cc1_slip_level(last)
        if kind == 'stall':
            # Never back out across the upstream reference or repeat a relief.
            if relief is None or relieved or position < 30 or extra-used < 16:
                break
            used += 15
            reverse = relief()
            if not math.isfinite(reverse) or not 5 <= reverse <= 17:
                raise ValueError('CC1 recovery reverse travel unconfirmed')
            position -= reverse
            relieved = True
            remaining = target - position
            if reactor.monotonic() >= deadline:
                break
        distance = int(min(_cc1_slip_cap(kind), remaining, extra-used))
        if distance < 1:
            break
        used += distance
        unit.logger.info(f'CC1 adaptive recovery: request={distance} mm, '
                         f'encoder_remaining={remaining:.1f} mm, motor_budget={extra-used} mm, slip={kind}')
        reached, sample = move(distance, remaining)
        if reached:
            return True, used
        e = checked(sample, distance)
        if e > remaining + 10:
            raise ValueError('CC1 recovery encoder outside physical envelope')
        position += e
        last = sample
    if tolerance and abs(target-position) <= tolerance:
        return True, used
    return False, used


def _cc1_relief_move(unit, lane, slot, *, reverse, guard):
    """One 15 mm opposite-direction ACE-only movement, on a clear gear path.

    The caller supplies its original connection/sensor invariants. A change
    to either boundary is a fault, not permission to continue the recovery.
    """
    ace = unit._ace
    serial = ace._serial
    reactor = unit.afc.reactor
    def check():
        guard()
        if (unit._ace is not ace or not ace.connected or ace._serial is not serial
                or serial is None or unit.printer.is_shutdown()
                or unit._feed_assist_active or unit._rollback_assist_active
                or not lane.hub_obj.state or lane.get_toolhead_pre_sensor_state()):
            raise ValueError('CC1 recovery relief lost safe path')
    def idle():
        check()
        status = _status_read(unit, ace, check)
        check()
        slots = status.get('slots', [])
        if (len(slots) != 4 or status.get('status') != 'ready'
                or status.get(EJECT_STATUS_KEY) is not True
                or status.get('feed_assist_count') != 0
                or any(r.get('index') != i or r.get('slot_status') != 'ready'
                       or r.get('status') not in ('ready','empty')
                       for i,r in enumerate(slots))
                or slots[slot].get('status') != 'ready'):
            raise ValueError('CC1 recovery relief requires verified idle')
    def row():
        check()
        result = _status_read(unit, ace, check, encoder=True)
        check()
        return result[FEED_INFO_KEY][slot]
    def sensor():
        check()
        return False
    rate = int(min(25, unit.retract_speed if reverse else unit.load_approach_speed))
    if rate < 1:
        raise ValueError('invalid CC1 recovery relief speed')
    idle()
    before = row()
    check()
    try:
        recovered = _cc1_free_ack(unit, slot,
                    'unwind_filament' if reverse else 'feed_filament',
                    15, rate, check, sensor, before, encoder_limit=17, sensor_referenced=False)
        if recovered is not None:
            hit, m, e, _ = recovered
            check()
            if hit or not 0 <= m <= 17 or not 5 <= e <= 17:
                raise ValueError('CC1 communication relief travel unconfirmed')
            return e
        check()
        if (not unit._wait_for_feed_complete(slot, 15, rate,
                SimpleNamespace(get_toolhead_pre_sensor_state=sensor))
                or unit._last_move_error is not None):
            raise ValueError('CC1 recovery relief movement not confirmed')
        idle()
        first = row()
        reactor.pause(reactor.monotonic() + .1)
        second = row()
        idle()
        m = abs(first['length'])
        e = -first['decoder'] if reverse else first['decoder']
        if (first != second or first == before or not 0 <= m <= 17
                or not 5 <= e <= 17 or unit._last_move_error is not None):
            raise ValueError('CC1 recovery relief encoder not confirmed')
        unit.logger.info(f'CC1 recovery relief: reverse={reverse}, motor={m}, encoder={e}')
        return e
    except Exception:
        if unit._ace is ace and ace.connected and ace._serial is serial:
            if reverse:
                ace.stop_unwind_filament(slot)
            else:
                unit._stop_feed_at_sensor(slot)
        raise


def _adaptive_transport(unit, lane, extruder, limit, gcmd, *, park_only=False, calibration_limit=None, cold_heater=None):
    """Prototype of normal heated, occupied-lane adaptive unload and parking.

    A single native transport replaces only _ace_unload_inner. No retries of
    uncertain movement, and no new motion after a failed or unconfirmed STOP.
    """
    afc, ace = unit.afc, unit._ace
    reactor = afc.reactor
    now = reactor.monotonic
    slot = unit._slot_map[lane.name]
    serial = ace._serial
    if serial is None:
        raise ValueError('no live serial connection')
    runout = not park_only and _cc1_runout_unload(unit, lane)
    if park_only:
        if cold_heater is not None:
            raise ValueError('cold extrusion not permitted during calibration')
        hub = lane.hub_obj
        if (not unit._operation_active or not hub or not hub.switch_pin
                or hub.is_virtual_pin() or not hub.state or lane.tool_loaded
                or (lane.get_toolhead_pre_sensor_state() and calibration_limit is None) or extruder.lane_loaded
                or unit._feed_assist_active or unit._rollback_assist_active):
            raise ValueError('park calibration requires occupied hub and unloaded toolhead')
        park = int(hub.hub_clear_move_dis)
        cap = int(max(hub.afc_bowden_length, hub.afc_unload_bowden_length) + park) if calibration_limit is None else calibration_limit + park + 100
        if not (0 < park < cap and 0 < unit.retract_speed <= 100):
            raise ValueError('invalid calibration park geometry')
    else:
        hub, speed, cap, park = _preconditions(unit, lane, extruder, limit, cold_heater=cold_heater, runout=runout)
    tool = lane.get_toolhead_pre_sensor_state
    slot_present = True
    moving = False
    stop_requested = False
    adaptive = not park_only and not runout and cold_heater is None
    communication = not park_only and cold_heater is None
    last_confirmed_row = None

    def guard():
        if unit._ace is not ace or not ace.connected or ace._serial is not serial or unit.printer.is_shutdown():
            raise ValueError('ACE2 connection changed or printer shutdown')

    def pause(seconds):
        reactor.pause(now() + seconds)

    def state(*, stopped=False):
        nonlocal slot_present
        from extras.AFC_ACE2 import ACETimeoutError
        if stopped:
            status = _status_read(unit, ace, guard)
        else:
            # Calibration's legacy in-motion poll: same two-second read as
            # the native waiter; a lost response conveys no slot state.
            guard()
            try:
                status = ace.get_status(timeout=2.)
            except ACETimeoutError:
                guard()
                return None
            guard()
        motion = _retract_slot_state(status, slot, allow_empty=runout)
        slot_present = status['slots'][slot]['status'] == 'ready'
        return motion

    def heartbeat(since):
        # The native async heartbeat is already running. Never initiate a
        # blocking status read in a sensor-controlled transport loop.
        guard()
        stamp = getattr(unit, '_hw_status_time', None)
        if stamp is not None and stamp > since:
            return stamp, _retract_slot_state(getattr(unit, '_cached_hw_status', None), slot, allow_empty=runout)
        return since, None

    def row():
        guard()
        if unit._feed_assist_active or unit._rollback_assist_active:
            raise ValueError('explicit measurement requires inactive assist')
        result = (_cc1_comm_read(unit, ace, guard, 'get_feed_info', exhausted_as_value=True) if communication else
                  ace.send_command('get_feed_info', timeout=2.))
        guard()
        if unit._feed_assist_active or unit._rollback_assist_active:
            raise ValueError('assist activated during measurement')
        _remember_encoder_sample(unit, ace, serial, result)
        return result[FEED_INFO_KEY][slot]

    def values(sample, requested, encoder_extra=2, *, encoder_limit=None):
        m, e = abs(sample['length']), -sample['decoder']
        if not (0 <= m <= requested + 2):
            raise ValueError('invalid motor travel (safety limit)')
        if not (0 <= e <= (requested + encoder_extra if encoder_limit is None else encoder_limit)):
            raise ValueError('invalid encoder travel')
        return m, e

    def start(distance, rate, *, sensor_controlled=False):
        nonlocal moving, stop_requested
        if state(stopped=True) != 'ready':
            raise ValueError('ACE2 not idle before retract')
        moving = True  # also on lost acknowledgement
        stop_requested = False
        # The native command is appropriate for independent finite moves.
        # Sensor-controlled moves must start their local supervision promptly;
        # use the native two-second read/assist ACK time, not length/speed+10.
        sent = now()
        if sensor_controlled:
            ace.send_command('unwind_filament', {'index': slot, 'length': distance,
                             'speed': rate, 'mode': 'normal'}, timeout=2.)
        else:
            ace.unwind_filament(slot, distance, rate)
        guard()
        # An acknowledged motor command is the start boundary, as in native
        # AFC. Do not pause one of two mechanically coupled drives for CMD6.
        # Completion is NOT inferred from ACK; local sensors, verified STOP
        # and the existing settled encoder checks still establish progress.
        return sent

    def stop():
        nonlocal moving, stop_requested
        stop_requested = True
        for _ in range(3):
            # Never stop a different/reconnected device via the old operation.
            if unit._ace is not ace or not ace.connected or ace._serial is not serial:
                break
            try:
                ace.stop_unwind_filament(slot)
                pause(.3)
                if state(stopped=True) == 'ready':
                    pause(.1)
                    if state(stopped=True) == 'ready':
                        moving = False
                        return
            except Exception:
                pass
        if communication:
            _cc1_stop_verified(unit,ace,slot,'stop_unwind_filament',guard,
                lambda: _cc1_stationary_read(unit,ace,slot,guard,allow_empty=runout))
            moving = False
            return
        raise ValueError('ACE2 STOP not confirmed; inspect path manually')

    def check_handoff_path():
        guard()
        t, h = tool(), hub.state
        if (type(t) not in (bool, int) or t != 0
                or type(h) not in (bool, int) or h != 1
                or moving or unit._feed_assist_active or unit._rollback_assist_active):
            raise ValueError('CC1 handoff requires stopped drives, clear toolhead and occupied hub')

    def stopped_values(requested, encoder_extra=2, *, encoder_limit=None, handoff=False,
                       baseline=None):
        nonlocal last_confirmed_row
        from extras.AFC_ACE2 import ACETimeoutError
        last = None
        peak_m = peak_e = 0
        sensor_handoff = handoff and adaptive
        for _ in range(5):
            pause(.1)
            if not park_only:
                if state(stopped=True) != 'ready':
                    stop()
                    raise ValueError('encoder measurement requires stopped motor')
                if sensor_handoff:
                    check_handoff_path()
                elif handoff and (tool() or not hub.state):
                    raise ValueError('handoff measurement requires clear tool and occupied hub')
            try:
                sample = row()
            except ACETimeoutError:
                if park_only:
                    raise  # calibration behavior unchanged
                # Retry only a read, not a movement, after verifying idle again.
                last = None
                continue
            if sensor_handoff:
                # Motor travel remains a hard safety ceiling. The encoder is
                # position accounting, NOT proof of the coupled handoff.
                m, e = abs(sample['length']), -sample['decoder']
                if not (math.isfinite(m) and 0 <= m <= requested + 2):
                    raise ValueError('invalid handoff motor travel (safety limit)')
                if not math.isfinite(e):
                    raise ValueError('invalid handoff encoder data')
            else:
                m, e = values(sample, requested, encoder_extra, encoder_limit=encoder_limit)
            idle = state(stopped=True) == 'ready'
            if not park_only and not idle:
                stop()
                raise ValueError('motor changed state during stopped encoder measurement')
            if sensor_handoff:
                check_handoff_path()
                peak_m = max(peak_m, m)
                if idle and sample == last:
                    last_confirmed_row = sample
                    # No encoder credit for a reading outside the signed
                    # geometric envelope. Hub clearance is the next reference.
                    credit = e if 0 < e <= requested else 0
                    # A zero motor counter is not a reason to reject a clear
                    # sensor: charge the entire bounded command instead.
                    debit = peak_m if m > 0 else requested + 2
                    if credit != e or credit == 0 or abs(m-e) > 5 or m == 0:
                        unit.logger.info(f'CC1 sensor handoff accepted: motor={m}, encoder={e}, '
                                         f'encoder_credit={credit}, motor_debit={debit}; toolhead clear')
                    return debit, credit
                last = sample
                continue
            if handoff:
                if tool() or not hub.state or m <= 0 or e <= 0 or abs(m-e) > 5:
                    raise ValueError('invalid stopped handoff sensor, progress or slip')
                if m < peak_m-1 or e < peak_e-1:
                    raise ValueError('stopped handoff counter regression')
                peak_m, peak_e = max(peak_m,m), max(peak_e,e)
            if idle and (m > 0 or (adaptive and e > 0)) and sample == last:
                if baseline is not None and sample == baseline:
                    raise ValueError('CC1 retract measurement did not change')
                last_confirmed_row = sample
                return (peak_m,peak_e) if handoff else (m,e)
            last = sample
        raise ValueError('no stable stopped encoder measurement of confirmed motion')

    def sync_handoff_recovery():
        """Bounded normal heated coupled retract; no reversal with engaged gears."""
        nonlocal last_confirmed_row, moving, stop_requested
        from extras.AFC_ACE2 import ACETimeoutError
        def path():
            guard()
            t, h = tool(), hub.state
            if (type(t) not in (bool, int) or t not in (0, 1)
                    or type(h) not in (bool, int) or h != 1
                    or unit._feed_assist_active or unit._rollback_assist_active):
                raise ValueError('CC1 sync recovery path or assist changed')
            return bool(t)

        def idle():
            path()
            if moving or state(stopped=True) != 'ready':
                raise ValueError('CC1 sync recovery requires confirmed stop')
            path()

        def measure(requested, baseline, *, after_lost_ack=False):
            nonlocal last_confirmed_row
            last = None
            peak_m = 0
            for _ in range(5):
                pause(.1)
                idle()
                try:
                    sample = dict(row())
                except ACETimeoutError:
                    last = None
                    continue
                idle()
                if (after_lost_ack and sample==baseline and not path() and sample==last):
                    check_handoff_path()
                    last_confirmed_row=sample
                    return True,requested+2,0
                if after_lost_ack and sample==baseline and not path():
                    last=sample
                    continue
                if (any(type(sample.get(k)) is not int for k in ('steps', 'length', 'decoder'))
                        or not 0 <= abs(sample['length']) <= requested + 2):
                    raise ValueError('CC1 sync recovery invalid motor or encoder row')
                m, e = abs(sample['length']), -sample['decoder']
                peak_m = max(peak_m, m)
                if sample == last:
                    occupied = path()
                    fresh = sample != baseline and (sample['steps'] > 0 or e > 0)
                    last_confirmed_row = sample
                    credit = e if fresh and 0 < e <= requested else 0
                    debit = peak_m if fresh and m > 0 else requested + 2
                    if not occupied:
                        # Physical clearance is decisive, even for zero or
                        # implausible encoder travel. Never credit a stale row.
                        check_handoff_path()
                        return True, debit, credit
                    # Still in gears: ONLY a fresh, directional, settled
                    # measurement of actual progress may authorize another leg.
                    if not fresh or credit < 2:
                        raise ValueError('CC1 sync recovery no confirmed reverse progress')
                    return False, debit, credit
                last = sample
            raise ValueError('CC1 sync recovery no stable stopped encoder measurement')

        afc.toolhead.wait_moves()
        idle()
        baseline = dict(row())
        if not path():
            idle()
            check_handoff_path()
            last_confirmed_row = baseline
            return 0, 0, 0
        motor_sum = encoder_sum = extra_used = 0
        # First leg retains configured sync_unload_mm. Two extra 25 mm legs
        # at most, charged against the same 300 mm downstream recovery reserve.
        recovery_deadline = None
        for attempt in range(3):
            if not path():
                idle()
                check_handoff_path()
                return motor_sum, encoder_sum, extra_used
            requested = limit if attempt == 0 else min(25, 50 - extra_used)
            if (requested < 1 or motor_sum + requested + 2 > cap - park
                    or (recovery_deadline is not None and now() >= recovery_deadline)):
                raise ValueError('CC1 sync recovery budget exhausted')
            if not extruder.get_heater().can_extrude:
                raise ValueError('CC1 sync recovery hotend cannot extrude')
            if attempt:
                extra_used += requested
                unit.logger.info(f'CC1 sync handoff recovery: attempt={attempt}/2, '
                                 f'request={requested} mm, encoder_total={encoder_sum} mm, '
                                 f'extra_remaining={50-extra_used} mm')
            if state(stopped=True) != 'ready':
                raise ValueError('ACE2 not idle before retract')
            def stop_coupled():
                nonlocal moving, stop_requested
                _cc1_stop_verified(unit,ace,slot,'stop_unwind_filament',guard,
                                   lambda: _cc1_stationary_read(unit,ace,slot,guard))
                moving = False
                stop_requested = True
            def mark_start():
                nonlocal moving,stop_requested
                moving = True
                stop_requested = False
            sent = _cc1_coupled_retract_start(unit,ace,slot,requested,speed,path,baseline,path,stop_coupled,mark_start)
            if sent is None:
                reached,m,e = measure(requested,baseline,after_lost_ack=True)
                if not reached:
                    raise ValueError('CC1 coupled retract clearance lost')
                return motor_sum+m,encoder_sum+e,extra_used
            moving = True
            stop_requested = False
            begun = now()
            # Include per-step wait_moves overhead; retain a hard finite
            # deadline as well as a hard commanded E distance ceiling.
            deadline = begun + requested / speed + math.ceil(requested / 5.) * .35 + 5.
            if recovery_deadline is not None:
                deadline = min(deadline, recovery_deadline)
            e_total = idle_frames = 0
            checked = sent
            while True:
                occupied = path()
                checked, seen = heartbeat(checked)
                if seen is not None:
                    idle_frames = idle_frames + 1 if seen == 'ready' else 0
                # Always inspect physical clearance after the previous E
                # step, INCLUDING the last step crossing the time boundary.
                if not occupied or not path():
                    break
                if (e_total >= requested or now() >= deadline
                        or (idle_frames >= 2 and now() >= begun + unit.feed_departure_timeout)):
                    break
                if not extruder.get_heater().can_extrude:
                    raise ValueError('CC1 sync recovery hotend cannot extrude')
                step = min(5, requested - e_total)
                afc.move_e_pos(-step, speed, 'CC1 adaptive unload', wait_tool=True)
                e_total += step
            afc.toolhead.wait_moves()
            stop()  # no new motion unless the existing double-idle STOP succeeds
            reached, m, e = measure(requested, baseline)
            motor_sum += m
            encoder_sum += e
            unit.logger.info(f'CC1 sync handoff leg: request={requested}, '
                             f'E={e_total}, motor_debit={m}, encoder_credit={e}, '
                             f'toolhead_clear={reached}')
            if reached:
                check_handoff_path()
                return motor_sum, encoder_sum, extra_used
            baseline = dict(last_confirmed_row)
            if recovery_deadline is None:
                recovery_deadline = now() + 30.
        # All three legs have completed STOP and settled measurement. Only
        # this terminal failure can enable manual recovery with occupied
        # toolhead. Never qualify ambiguous ACK/STOP/measurement errors.
        if not moving and stop_requested and path():
            raise _CC1ManualHandoffError('CC1 sync handoff recovery exhausted; toolhead still occupied')
        raise ValueError('CC1 sync handoff recovery exhausted; toolhead still occupied')

    try:
        handoff_recovery_used = 0
        encoder_used = motor_used = 0
        handoff_required = not park_only
        if not park_only:
            afc.toolhead.wait_moves()
            if adaptive:
                _cc1_stop_unload_assist(unit, ace, slot, guard)
            else:
                unit._stop_feed_assist(slot)
                if communication and (unit._feed_assist_active or unit._rollback_assist_active):
                    _cc1_stop_unload_assist(unit,ace,slot,guard,allow_empty=runout)
            if unit._feed_assist_active or unit._rollback_assist_active:
                raise ValueError('ACE2 assist stop not confirmed')
            # Re-read physical switches AFTER the native quick pull/cut/tip
            # phase and after stopping rollback assist, not from stale status.
            if runout:
                if state(stopped=True) != 'ready':
                    raise ValueError('runout: ACE not idle after rollback assist')
                h, t = hub.state, tool()
                if any(type(v) not in (bool, int) or v not in (0, 1) for v in (h, t)):
                    raise ValueError(f'runout: unknown sensor state hub={h!r}, toolhead={t!r}')
                unit.logger.info(f'CC1 runout {lane.name}: after assist hub={bool(h)} toolhead={bool(t)} slot_present={slot_present}')
                # A continuous path cannot have filament at the downstream
                # switch but none at the upstream switch. Do not fast-pull
                # potentially disconnected material or mark it cleared.
                if t and not h:
                    raise ValueError('runout: hub clear but toolhead occupied after rollback assist; inspect continuous path')
                handoff_required = bool(t)
                if not t:
                    lane.unsync_to_extruder(gcmd=gcmd)
        if handoff_required:
            if adaptive:
                m, e, handoff_recovery_used = sync_handoff_recovery()
            else:
                # Sensor-referenced search, no CMD76 while either motor moves.
                requested = limit
                if communication:
                    if state(stopped=True) != 'ready':
                        raise ValueError('ACE2 not idle before retract')
                    def runout_path():
                        guard()
                        if not hub.state or unit._feed_assist_active or unit._rollback_assist_active:
                            raise ValueError('runout coupled retract path changed')
                        return bool(tool())
                    def stop_runout():
                        nonlocal moving,stop_requested
                        _cc1_stop_verified(unit,ace,slot,'stop_unwind_filament',guard,
                            lambda: _cc1_stationary_read(unit,ace,slot,guard,allow_empty=True))
                        moving=False
                        stop_requested=True
                    def mark_runout():
                        nonlocal moving,stop_requested
                        moving=True
                        stop_requested=False
                    sent = _cc1_coupled_retract_start(unit,ace,slot,requested,speed,runout_path,None,
                                                      runout_path,stop_runout,mark_runout)
                    # No E moves on missing ACK. If sensor already cleared, use
                    # the original stopped measurement and existing runout checks.
                    if sent is None:
                        sent = now()
                else:
                    sent = start(requested, speed, sensor_controlled=True)
                begun = now()
                deadline = begun + requested / speed + 5.
                e_total = 0
                checked = sent
                idle_frames = 0
                while now() < deadline:
                    guard()
                    if not hub.state:
                        raise ValueError('hub cleared during handoff')
                    checked, seen = heartbeat(checked)
                    if seen is not None:
                        idle_frames = idle_frames + 1 if seen == 'ready' else 0
                    if not hub.state or unit._feed_assist_active or unit._rollback_assist_active:
                        raise ValueError('path or assist changed during handoff')
                    if not tool():
                        if moving:
                            stop()
                        break
                    # A single transient ready frame is not completion. Two
                    # fresh ready frames after native departure grace, with the
                    # sensor still occupied, indicate a premature stop.
                    if (e_total >= limit or (idle_frames >= 2 and
                            now() >= begun + unit.feed_departure_timeout)):
                        raise ValueError('toolhead sensor still occupied at search limit')
                    step = min(5, limit - e_total)
                    if cold_heater is None:
                        afc.move_e_pos(-step, speed, 'CC1 adaptive unload', wait_tool=True)
                    else:
                        cold_retract_step_preview(unit, lane, extruder, cold_heater, step, speed)
                    e_total += step
                else:
                    raise ValueError('adaptive handoff timeout')
                if tool() or not hub.state:
                    raise ValueError('adaptive handoff clearance not stable')
                if adaptive:
                    afc.toolhead.wait_moves()
                    check_handoff_path()
                m, e = stopped_values(requested, encoder_extra=5, handoff=True)
                if adaptive:
                    check_handoff_path()
                elif tool() or not hub.state or e <= 0 or abs(m-e) > 5 or e > limit:
                    raise ValueError('adaptive handoff final progress invalid')
            encoder_used, motor_used = e, m
            # CC1 toolhead switch is upstream of the drive gears: a clear
            # switch after confirmed STOP is the mechanical handoff reference.
            # No additional slow ACE-only movement or encoder correction.
            lane.unsync_to_extruder(gcmd=gcmd)
            if tool() or not hub.state or unit._feed_assist_active or unit._rollback_assist_active:
                raise ValueError('path or assist changed before fast retract')
            unit.logger.info(f'CC1 unload {lane.name}: toolhead clear, handoff motor={m} encoder={e}; fast retract')
        encoder_remaining = cap - encoder_used
        motor_remaining = cap - motor_used
        # Same first-leg motor ceiling as dev41; the position is encoder-only.
        remaining = min(encoder_remaining, motor_remaining)
        if remaining <= 0:
            raise ValueError('no remaining retract path or motor safety budget')
        # Fast return until the physical hub clears; one bounded correction
        # for the same measured premature stop as in the older hybrid.
        comm_hub_measurement = None

        def comm_leg(method, distance, rate, path, baseline, encoder_limit, *, sensor_referenced=True):
            nonlocal moving, stop_requested
            if state(stopped=True) != 'ready':
                raise ValueError('CC1 communication motion requires idle ACE')
            if baseline is None and adaptive:
                baseline = row()
            moving = True
            stop_requested = False
            result = _cc1_free_ack(unit, slot, method, distance, rate,
                                   guard, path, baseline, encoder_limit=encoder_limit,
                                   sensor_referenced=sensor_referenced,allow_empty=runout)
            if result is not None:
                moving = False
                stop_requested = True
            return result

        def to_hub(distance):
            nonlocal comm_hub_measurement, last_confirmed_row
            comm_hub_measurement = None
            if communication:
                def comm_path():
                    guard()
                    t, h = tool(), hub.state
                    if (type(t) not in (bool,int) or t != 0
                            or type(h) not in (bool,int) or h not in (0,1)):
                        raise ValueError('CC1 retract communication path changed')
                    return not h
                sent = now()
                recovered = comm_leg('unwind_filament', distance, unit.retract_speed,
                                     comm_path, last_confirmed_row, distance + 2)
                if recovered is not None:
                    hit, mm, ee, last_confirmed_row = recovered
                    comm_hub_measurement = (mm, ee)
                    if runout and state(stopped=True) != 'ready':
                        raise ValueError('runout retract stop not confirmed')
                    return hit
            else:
                sent = start(distance, unit.retract_speed, sensor_controlled=True)
            begun = now()
            if park_only:
                # Preserve calibration sensor search; tolerate lost status reads.
                deadline = begun + distance / unit.retract_speed + 30.
                next_poll, idle = begun + .6, 0
                tool_cleared = not tool()
                while now() < deadline:
                    guard()
                    if tool() and (calibration_limit is None or tool_cleared):
                        raise ValueError('toolhead sensor reoccupied during retract')
                    if not tool():
                        tool_cleared = True
                    if not hub.state:
                        if tool():
                            raise ValueError('hub cleared before toolhead')
                        stop()
                        return True
                    if now() >= next_poll:
                        idle = idle + 1 if state() == 'ready' else 0
                        next_poll = now() + .5
                        if idle >= 2:
                            stop()
                            return not hub.state
                    pause(.05)
                raise ValueError('hub sensor did not clear during retract')

            # Normal unload: the acknowledged, finite motor request and the
            # local hub switch bound the motion. No synchronous CMD6 or CMD76
            # in this loop. Leave native asynchronous heartbeat unchanged.
            # A ready heartbeat is not proof of completion; only the hub and
            # a confirmed stop establish the reference. Fresh error/status
            # frames can still abort without issuing an additional request.
            deadline = begun + distance / unit.retract_speed + 3.
            checked = sent

            def local_path():
                guard()
                t, h = tool(), hub.state
                if any(type(v) not in (bool, int) or v not in (0, 1) for v in (t, h)):
                    raise ValueError('unknown local sensor during retract')
                if t:
                    raise ValueError('toolhead sensor reoccupied during retract')
                if unit._feed_assist_active or unit._rollback_assist_active:
                    raise ValueError('assist changed during retract')
                return h

            while True:
                occupied = local_path()
                checked, _ = heartbeat(checked)
                if not occupied or now() >= deadline:
                    # Even at the time limit, STOP is sent and confirmed before
                    # considering any measurement or further movement. The
                    # existing exhaustion correction validates settled counters
                    # against the full commanded travel; no blind replay.
                    stop()
                    return not local_path()
                reactor.pause(min(deadline, now() + .05))

        # In a native runout, a path already clear after assist does not
        # need another hub search. Do not invent a park reference.
        if runout and (tool() not in (False, 0) or hub.state not in (False, True, 0, 1)):
            raise ValueError('runout: sensor changed before hub return')
        hub_reference = bool(hub.state) or not runout
        cleared = to_hub(remaining) if hub_reference else True
        recovery_used = 0
        if not cleared and adaptive:
            def safe_path():
                guard()
                if (tool() or not hub.state or unit._feed_assist_active
                        or unit._rollback_assist_active):
                    raise ValueError('CC1 retract recovery path changed')
            def hub_values(d, r, baseline):
                if comm_hub_measurement is not None:
                    mm, ee = comm_hub_measurement
                    if not (0 <= mm <= d+2 and 0 <= ee <= r+2 and (mm > 0 or ee > 0)):
                        raise ValueError('CC1 communication hub measurement outside envelope')
                    return mm, ee
                return stopped_values(d, encoder_limit=r+2, baseline=baseline)
            m, e = hub_values(remaining, encoder_remaining, last_confirmed_row)
            def correct(d, r):
                safe_path()
                before = last_confirmed_row
                if to_hub(d):
                    return True, None
                mm, ee = hub_values(d, r, before)
                safe_path()
                return False, (d, mm, ee)
            # After the coupled handoff the gear path is clear. One forward
            # relief is allowed only if sufficient retract progress is proven.
            def relief():
                nonlocal last_confirmed_row
                ee = _cc1_relief_move(unit, lane, slot, reverse=False, guard=safe_path)
                safe_path()
                last_confirmed_row = row()
                return ee
            safe_path()
            cleared, recovery_used = _cc1_recovery(unit, encoder_remaining,
                [(remaining,m,e)], correct, extra=300-handoff_recovery_used, relief=relief)
        elif not cleared:
            m, e = (comm_hub_measurement if comm_hub_measurement is not None else
                    stopped_values(remaining, encoder_limit=encoder_remaining + 2))
            # Sensor still occupied: only a verified bounded slip can justify
            # one correction. Its length is the remaining encoder path,
            # never motor minus encoder. Preserve the old +300mm motor ceiling.
            delta = load_slip_distance([(remaining, m, e)], target=encoder_remaining)
            if (not delta or motor_used + m + delta > cap + 300
                    or tool() or not hub.state):
                raise ValueError('hub still occupied, no plausible slip correction')
            unit.logger.info(f'CC1 unload: bounded encoder correction {delta} mm')
            cleared = to_hub(delta)
        if not cleared or tool() or hub.state:
            if adaptive and not cleared and not tool() and hub.state:
                raise _CC1ManualParkError('Hub still occupied after bounded retract recovery. Check filament path.')
            raise ValueError('path occupied after retract stop')
        if runout and any(type(v) not in (bool, int) or v not in (0, 1) for v in (tool(), hub.state)):
            raise ValueError('runout: local sensor clearance not confirmed')
        # Runout may leave the tail outside the ACE drive or already clear.
        # Only park from an observed hub reference with a present slot.
        parked = not runout or (hub_reference and slot_present)
        if parked:
            # Native wait helper for the final bounded parking movement.
            def park_sensor():
                guard()
                t, h = tool(), hub.state
                if (any(type(v) not in (bool,int) or v not in (0,1) for v in (t,h))
                        or t or h or unit._feed_assist_active or unit._rollback_assist_active):
                    raise ValueError('park recovery path changed')
                return False
            if adaptive:
                park_sensor()
            park_baseline = row() if adaptive else last_confirmed_row if communication else None
            if adaptive:
                park_sensor()
            tolerance = 10 if park_only else 5
            def park_leg(d, rate, baseline, encoder_limit):
                nonlocal moving, last_confirmed_row
                recovered = comm_leg('unwind_filament', d, rate, park_sensor,
                                     baseline, encoder_limit, sensor_referenced=False)
                if recovered is not None:
                    hit, mm, ee, last_confirmed_row = recovered
                    if hit or not 0 <= mm <= d+2 or not 0 <= ee <= encoder_limit or not (mm > 0 or ee > 0):
                        raise ValueError('CC1 communication park measurement invalid')
                    park_sensor()
                    return mm, ee
                if not unit._wait_for_feed_complete(slot,d,rate,
                            SimpleNamespace(get_toolhead_pre_sensor_state=park_sensor)):
                    _cc1_finish_after_wait(unit,ace,slot,'stop_unwind_filament',guard,
                                           park_sensor,baseline,d,encoder_limit,allow_empty=runout)
                if unit._last_move_error is not None:
                    raise ValueError('native park movement failed')
                if state(stopped=True) != 'ready':
                    raise ValueError('park stop not confirmed')
                moving = False
                return stopped_values(d, encoder_extra=tolerance,
                                      encoder_limit=encoder_limit, baseline=baseline)
            if communication:
                m, e = park_leg(park, unit.retract_speed, park_baseline, park+tolerance)
            else:
                start(park, unit.retract_speed)
                if (not unit._wait_for_feed_complete(slot, park, unit.retract_speed, None)
                        or unit._last_move_error is not None):
                    raise ValueError('native park movement failed')
                if state(stopped=True) != 'ready':
                    raise ValueError('park stop not confirmed')
                moving = False
                m, e = stopped_values(park, encoder_extra=tolerance, baseline=park_baseline)
            if adaptive:
                if tool() or hub.state:
                    raise ValueError('path occupied during parking')
                if e > park + tolerance:
                    raise ValueError('park encoder overtravel')
                if e < park - tolerance:
                    def park_correct(d, r):
                        nonlocal moving
                        park_sensor()
                        before = last_confirmed_row
                        rate = min(unit.retract_speed, unit.load_approach_speed)
                        mm, ee = park_leg(d, rate, before, r+tolerance)
                        park_sensor()
                        return False, (d,mm,ee)
                    ok, _ = _cc1_recovery(unit, park, [(park,m,e)], park_correct,
                                            extra=300-handoff_recovery_used-recovery_used, tolerance=tolerance)
                    if not ok:
                        raise _CC1ManualParkError('Park position not reached within recovery budget. Check filament path.')
            else:
                if tool() or hub.state or e <= 0 or abs(e-park) > tolerance:
                    raise ValueError('park encoder position not confirmed')
                if abs(m-e) > 20:
                    raise ValueError('park motor/encoder slip')
    finally:
        if moving and not stop_requested:
            stop()
    if park_only:
        return m, e
    unit._log_delta('CC1 adaptive unwind complete')
    unit._set_hub_state(lane, False)
    # Preserve the physical park reference; never advertise an empty slot as staged.
    lane.loaded_to_hub = (parked and slot_present) if runout else True
    unit.lane_tool_unloaded(lane, gcmd=gcmd)
    unit._hub_load_suppressed.add(lane.name)
    context = getattr(unit, '_cc1_runout_context', None)
    if runout and context is not None and context['lane'] is lane:
        guard()
        context['transport_done'] = True
        context['parked'] = bool(lane.loaded_to_hub)
    return True


def bind_unload_preview(unit, search_mm=100):
    """Offline tests only. Not called by the Klipper entry point."""
    if getattr(unit, '_cc1_preview_bound', False):
        raise ValueError('CC1 preview already bound')
    if unit.type != 'ACE2':
        raise ValueError('CC1 preview requires native ACE2')
    install_decoder(unit)
    _cc1_bind_unload_assist(unit)
    original = unit.unit_unload_lane
    cold_scope = None

    def fail(lane, exc, gcmd, ace=None, serial=None):
        # prepare_unload can arm rollback assist BEFORE the outer preflight.
        # Stop it before handle_lane_failure runs a potentially long pause
        # macro. Never address a new connection. Native finish_unload still
        # owns final cleanup and can retry a failed native assist STOP.
        slot = unit._slot_map.get(lane.name)
        if slot is not None and slot in unit._rollback_assist_active:
            unit._assist_suppressed.add(slot)
            if _encoder_connection(unit, ace, serial):
                try:
                    unit._stop_feed_assist(slot)
                except Exception as stop_exc:
                    unit.logger.warning(f'CC1 unload assist stop failed: {stop_exc}')
            if slot in unit._rollback_assist_active:
                exc = ValueError(str(exc) + '; rollback assist stop not confirmed')
        unit.afc.error.handle_lane_failure(lane, 'CC1 adaptive unload: ' + str(exc),
                                           pause=unit.afc.function.in_print(), gcmd=gcmd)
        return False

    def outer(self, lane, extruder, gcmd):
        ace = self._ace
        serial = ace._serial if ace else None
        try:
            heater = cold_scope[2] if cold_scope is not None and cold_scope[:2] == (lane, gcmd) else None
            failure = getattr(self,'_cc1_unload_assist_failure',None)
            self._cc1_unload_assist_failure = None
            if failure is not None and failure[0] is lane:
                raise ValueError('rollback assist start unconfirmed: '+str(failure[1]))
            runout = _cc1_runout_unload(self, lane)
            if runout:
                self.logger.info(f'CC1 runout {lane.name}: preflight hub={getattr(lane.hub_obj, "state", None)!r} toolhead={lane.get_toolhead_pre_sensor_state()!r} tool_loaded={lane.tool_loaded!r} lane_loaded={extruder.lane_loaded!r}')
            _preconditions(self, lane, extruder, search_mm, cold_heater=heater, runout=runout)
        except Exception as exc:
            return fail(lane, exc, gcmd, ace, serial)
        if heater is None:
            return original(lane, extruder, gcmd=gcmd)
        afc = self.afc
        move = afc.move_e_pos
        # Native Quick Pull is the first synchronous call; restore immediately.
        def skip(amount, speed, log_string='', wait_tool=False):
            afc.move_e_pos = move
            if (amount, speed, log_string, wait_tool) != (-2, extruder.tool_unload_speed, 'Quick Pull', False):
                raise ValueError('native quick pull signature changed')
        afc.move_e_pos = skip
        try:
            return original(lane, extruder, gcmd=gcmd)
        finally:
            if afc.move_e_pos is skip:
                afc.move_e_pos = move

    def inner(self, lane, extruder, gcmd):
        slot = self._slot_map.get(lane.name)
        ace = self._ace
        serial = ace._serial if ace else None
        try:
            return _adaptive_transport(self, lane, extruder, search_mm, gcmd, cold_heater=cold_scope[2] if cold_scope is not None and cold_scope[:2] == (lane, gcmd) else None)
        except Exception as exc:
            if getattr(exc, 'manual_park', False):
                mark = getattr(self, '_cc1_park_failure', None)
                if mark is not None:
                    try:
                        mark(lane, exc, ace, serial)
                    except Exception as mark_exc:
                        self.logger.warning('CC1 manual recovery context not captured: '+str(mark_exc))
            if slot is not None:
                # Native watchdog/reconcile consult this set. A later confirmed
                # load already uses explicit=True and re-enables normal assist.
                self._assist_suppressed.add(slot)
            return fail(lane, exc, gcmd, ace, serial)

    unit._ace_unload_inner = MethodType(inner, unit)
    unit.unit_unload_lane = MethodType(outer, unit)
    unit._cc1_preview_bound = True

    cold_bound = False

    def bind_cold():
        nonlocal cold_bound
        if cold_bound:
            raise ValueError("CC1 cold preview already bound")
        afc = unit.afc
        sequence = afc.unload_sequence
        validate = afc.validate_cold_unload

        def cold_sequence(lane, hub, extruder, *, cold_unload=False, gcmd):
            nonlocal cold_scope
            if cold_scope is not None:
                raise ValueError("nested unload during CC1 cold operation")
            if not cold_unload or lane.unit_obj is not unit:
                return sequence(lane, hub, extruder, cold_unload=cold_unload, gcmd=gcmd)
            try:
                if (cold_scope is not None or unit._operation_active
                        or not unit.supports_cold_unload or not afc.tool_cut or afc.form_tip
                        or lane.custom_unload_cmd or afc.next_lane_load is not None
                        or not afc.lanes.get(lane.name) is lane):
                    raise ValueError('unsupported manual cold unload context')
                heater = _cold_heater(unit, lane, extruder)
                _preconditions(unit, lane, extruder, search_mm, cold_heater=heater)
            except Exception as exc:
                return fail(lane, exc, gcmd)
            cold_scope = (lane, gcmd, heater)
            try:
                return sequence(lane, hub, extruder, cold_unload=True, gcmd=gcmd)
            finally:
                cold_scope = None

        def cold_validate(lane):
            if cold_scope is not None and lane is cold_scope[0]:
                return True  # checked before entering native sequence; no warm fallback
            return validate(lane)

        afc.unload_sequence = cold_sequence
        afc.validate_cold_unload = cold_validate
        cold_bound = True

    # Explicit offline activation only; no startup registration.
    return bind_cold


# CC1 load adaptation: home on the external hub, then bounded Bowden feed.
# Uses native feed waiter, gear push, assist and outer state management.
# No native source file changes. Offline preview only.
def _home_hub(unit, lane, overshoot, *, adaptive=False):
    hub, ace = lane.hub_obj, unit._ace
    tool = lane.get_toolhead_pre_sensor_state
    if (not hub or not hub.switch_pin or hub.is_virtual_pin() or hub.state or tool()
            or lane.tool_loaded or not unit._operation_active or not ace or not ace.connected
            or unit._feed_assist_active or unit._rollback_assist_active):
        raise ValueError('hub homing requires a clear physical path and idle assist')
    slot = unit._get_slot(lane.name)
    distance = lane.dist_hub + overshoot
    speed = unit.feed_speed
    if (not math.isfinite(overshoot) or overshoot < 0 or not math.isfinite(distance)
            or lane.dist_hub <= 0 or distance <= 0 or not math.isfinite(speed) or speed <= 0):
        raise ValueError('invalid hub homing geometry')
    serial = ace._serial
    if serial is None:
        raise ValueError('no live serial connection')

    def guard():
        if unit._ace is not ace or not ace.connected or ace._serial is not serial or unit.printer.is_shutdown():
            raise ValueError('ACE2 connection changed or printer shutdown')
        if unit._feed_assist_active or unit._rollback_assist_active:
            raise ValueError('explicit hub motion requires inactive assist')

    def check_idle():
        guard()
        status = _status_read(unit, ace, guard)
        guard()
        slots = status.get('slots', [])
        if (len(slots) != 4 or status.get('status') != 'ready'
                or slots[slot].get('status') != 'ready'
                or any(r.get('slot_status') != 'ready' or r.get('status') not in ('ready', 'empty') for r in slots)):
            raise ValueError('ACE2 not idle or target filament absent')

    def reached():
        guard()
        return hub.state or tool()

    if not unit._wait_for_ace_ready():
        raise ValueError('ACE2 not ready for hub homing')
    check_idle()
    if reached():
        raise ValueError('path changed before hub homing')
    def row():
        guard()
        result = _status_read(unit, ace, guard, encoder=True)
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        try:
            return result[FEED_INFO_KEY][slot]
        except (KeyError, TypeError, IndexError):
            return None

    last_row = None

    def feed(length, *, correction=False, remaining=None):
        nonlocal last_row
        check_idle()
        if reached():
            raise ValueError('path changed before hub feed')
        before = last_row
        if correction and before is None:
            raise ValueError('CC1 hub correction lacks baseline')
        rate = speed if not correction else unit.load_approach_speed
        if adaptive:
            if before is None:
                before = row()
            check_idle()
            def comm_path():
                guard()
                t, h = tool(), hub.state
                if (type(t) not in (bool,int) or t != 0
                        or type(h) not in (bool,int) or h not in (0,1)):
                    raise ValueError('CC1 hub communication path changed')
                return h
            recovered = _cc1_free_ack(unit, slot, 'feed_filament', length, rate,
                                      guard, comm_path, before,
                                      encoder_limit=(distance if remaining is None else remaining)+10)
            if recovered is not None:
                hit, m, e, last_row = recovered
                if hit:
                    return True, None
                if not _cc1_encoder_progress_valid(length, m, e):
                    raise ValueError('CC1 hub communication incomplete movement')
                return False, (length, m, e)
        else:
            ace.feed_filament(slot, length, rate)
        guard()
        sensor = SimpleNamespace(get_toolhead_pre_sensor_state=reached)
        done = unit._wait_for_feed_complete(slot, length,
                    speed if not correction else unit.load_approach_speed, sensor)
        guard()
        if not done and adaptive and unit._last_move_error is None and not tool():
            _cc1_finish_after_wait(unit,ace,slot,'stop_feed_filament',guard,
                comm_path,before,length,(distance if remaining is None else remaining)+10)
            done = True
        if not done or unit._last_move_error is not None or tool():
            raise ValueError('hub feed not confirmed')
        check_idle()
        hit = bool(hub.state)
        first = None if hit else row()
        unit.afc.reactor.pause(unit.afc.reactor.monotonic() + .1)
        second = None if hit else row()
        check_idle()
        if bool(hub.state) != hit or tool():
            raise ValueError('hub homing sensor state changed after stop')
        if hit:
            return True, None
        if first is not None and first == second and (not correction or first != before):
            try:
                m, e = abs(first['length']), first['decoder']
                # The physical search envelope is independent of a correction motor request.
                if (math.isfinite(m) and math.isfinite(e)
                        and (_cc1_encoder_progress_valid(length,m,e) if adaptive
                             else 0 < m <= length+10 and abs(m-length)<=10)
                        and 0 <= e <= (distance if remaining is None else remaining) + 10):
                    last_row = first
                    return False, (length, m, e)
            except (KeyError, TypeError, ValueError):
                pass
        raise ValueError('unconfirmed exhausted hub feed')

    try:
        if getattr(unit, "_cc1_initial_bound", False):
            lane._load_state = False
        hit, sample = feed(distance)
        if hit:
            return
        if adaptive:
            hit, _ = _cc1_recovery(unit, distance, [sample],
                                   lambda d, r: feed(d, correction=True, remaining=r))
            if hit:
                return
            if getattr(unit, '_cc1_normal_load', lambda lane: False)(lane):
                _cc1_note_load_failure(unit, lane, 'hub', 'Hub sensor not reached within bounded feed')
        else:
            correction = load_slip_distance([sample])
            if correction:
                hit, _ = feed(correction)
                if hit:
                    return
        raise ValueError('hub sensor not reached within bounded CC1 feed')
    except Exception:
        # No retry or blind retract. Do not send a stop to another connection.
        if unit._ace is ace and ace.connected and ace._serial is serial:
            unit._stop_feed_at_sensor(slot)
        raise


def _feed_bowden(unit, lane, reserve, *, measurement_limit=None):
    """Bounded CC1 feed phases using the native transport and sensor waiter."""
    hub, ace = lane.hub_obj, unit._ace
    slot = unit._get_slot(lane.name)
    reactor = unit.afc.reactor
    serial = ace._serial
    phases = ([(measurement_limit, unit.load_approach_speed)] if measurement_limit is not None
              else bowden_phases(hub.afc_bowden_length, unit.load_approach_length,
                                 reserve, unit.feed_speed, unit.load_approach_speed))
    tool = lane.get_toolhead_pre_sensor_state

    def guard():
        if (unit._ace is not ace or not ace.connected or ace._serial is not serial
                or serial is None or unit.printer.is_shutdown()):
            raise ValueError('ACE2 connection changed or printer shutdown')
        if not hub.state:
            raise ValueError('hub sensor lost during Bowden feed')
        if unit._feed_assist_active or unit._rollback_assist_active:
            raise ValueError('explicit Bowden motion requires inactive assist')

    def idle():
        guard()
        status = _status_read(unit, ace, guard)
        guard()
        slots = status.get('slots', [])
        if (len(slots) != 4 or status.get('status') != 'ready'
                or slots[slot].get('status') != 'ready'
                or any(r.get('slot_status') != 'ready' or r.get('status') not in ('ready', 'empty') for r in slots)):
            raise ValueError('ACE2 not idle or target filament absent')

    def sensor():
        guard()
        return tool()

    def row(*, retry=True):
        guard()
        # Normal reads retain existing timeout handling. Settling gets one
        # extra request only; never retry the motor command or this read.
        result = (_status_read(unit, ace, guard, encoder=True) if retry else
                  ace.send_command('get_feed_info', timeout=2.))
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        try:
            return result[FEED_INFO_KEY][slot]
        except (KeyError, TypeError, IndexError):
            return None

    previous = None

    def feed(distance, speed, encoder_limit):
        nonlocal previous
        idle()
        if sensor():
            raise ValueError('toolhead sensor changed before feed')
        try:
            if measurement_limit is None and previous is None:
                previous = row()
                if previous is None or sensor():
                    raise ValueError('Bowden baseline unavailable or path changed')
            if measurement_limit is None:
                recovered = _cc1_free_ack(unit, slot, 'feed_filament', distance, speed,
                                          guard, sensor, previous, encoder_limit=encoder_limit)
                if recovered is not None:
                    hit, m, e, previous = recovered
                    if hit:
                        return True, None
                    if not _cc1_encoder_progress_valid(distance,m,e):
                        raise ValueError('CC1 Bowden communication incomplete movement')
                    return False, (distance, m, e)
            else:
                ace.feed_filament(slot, distance, speed)
            if not unit._wait_for_feed_complete(slot, distance, speed,
                    SimpleNamespace(get_toolhead_pre_sensor_state=sensor)):
                if measurement_limit is not None:
                    raise ValueError('Bowden feed not confirmed')
                _cc1_finish_after_wait(unit,ace,slot,'stop_feed_filament',guard,
                                       sensor,previous,distance,encoder_limit)
            if unit._last_move_error is not None:
                raise ValueError('native ACE2 feed error')
            idle()
            reached = sensor()
            first = row()
            reactor.pause(reactor.monotonic() + .1)
            second = row()
            # Only an exhausted normal Bowden phase may use this one-shot
            # settling check. Both original rows must already be plausible.
            # Changed motor counters or invalid travel are not settling.
            def plausible(r):
                return (r is not None and _cc1_encoder_progress_valid(distance,abs(r['length']),r['decoder'])
                        and 0 < r['decoder'] <= encoder_limit)

            settled_retry = (measurement_limit is None and not reached
                             and first != second and plausible(first)
                             and plausible(second)
                             and first['steps'] == second['steps']
                             and first['length'] == second['length'])
            if settled_retry:
                # Confirm stationary before waiting. Do not send another feed.
                idle()
                if sensor() != reached or unit._last_move_error is not None:
                    raise ValueError('Bowden state changed before settling check')
                reactor.pause(reactor.monotonic() + .5)
                if sensor() != reached or unit._last_move_error is not None:
                    raise ValueError('Bowden state changed during settling check')
                first, second = second, row(retry=False)
            idle()
            current = sensor()
            if current != reached:
                if measurement_limit is not None:
                    raise ValueError('toolhead sensor changed after feed')
                reached = _cc1_settle_bowden_sensor(unit, ace, slot, guard, sensor,
                    reached, current, first, second, previous, distance, encoder_limit)
            if settled_retry:
                if unit._last_move_error is not None:
                    raise ValueError('native ACE2 feed error during settling check')
                if first == second:
                    unit.logger.info(f"CC1 Bowden encoder settled: slot {slot}, "
                                     f"motor={first['length']}, encoder={first['decoder']}")
            sample = None
            if first is not None and first == second:
                m, e = abs(first['length']), first['decoder']
                if (math.isfinite(m) and math.isfinite(e) and
                        (_cc1_encoder_progress_valid(distance,m,e) if measurement_limit is None
                         else 0 < m <= distance+10) and 0 <= e <= encoder_limit):
                    sample = (distance, m, e)
            # A stopped positive counter is only from the acknowledged current
            # movement; an exhausted move must have plausible motor completion
            # before another command. Motor travel is a safety check only.
            if not reached:
                if (sample is None
                        or (measurement_limit is not None and
                            (sample[2] <= 0 or abs(sample[1]-distance)>10))
                        or (measurement_limit is None and first == previous)):
                    raise ValueError('unconfirmed exhausted Bowden feed')
                if unit._last_move_error is not None:
                    raise ValueError('native ACE2 feed error at completion')
                previous = first
            return reached, sample
        except Exception:
            if unit._ace is ace and ace.connected and ace._serial is serial:
                unit._stop_feed_at_sensor(slot)
            raise

    if measurement_limit is not None:
        reached, sample = feed(measurement_limit, unit.load_approach_speed, measurement_limit + 10)
        if not reached or sample is None or sample[2] <= 0:
            raise ValueError('calibration requires confirmed sensor and fresh encoder travel')
        return sample[2], sample[1]
    samples = []
    target = sum(distance for distance, _ in phases)
    for motor_limit, speed in phases:
        remaining = target - sum(sample[2] for sample in samples)
        distance = min(motor_limit, remaining)
        if distance < 1:
            break
        # Motor phase limit and remaining physical encoder envelope are distinct.
        # A valid encoder overrun in the fast phase shortens the slow phase.
        reached, sample = feed(distance, speed, remaining + 10)
        if reached:
            return
        samples.append(sample)
    def relief():
        nonlocal previous
        e = _cc1_relief_move(unit, lane, slot, reverse=True, guard=guard)
        previous = None  # force a fresh baseline after opposite movement
        return e

    normal_load = getattr(unit, '_cc1_normal_load', lambda lane: False)
    if normal_load(lane):
        reached, _, reason = _cc1_bowden_recovery(unit, target, samples,
            lambda d, r, slow: feed(d, min(25, unit.load_approach_speed) if slow else unit.load_approach_speed,
                                    r + 10), relief)
        if reached:
            return
        _cc1_note_load_failure(unit, lane, 'bowden', reason)
        raise ValueError('CC1 Bowden: '+reason+'. Check filament path.')
    reached, _ = _cc1_recovery(unit, target, samples,
        lambda d, r: feed(d, unit.load_approach_speed, r + 10), relief=relief)
    if reached:
        return
    raise ValueError('toolhead sensor not reached within bounded CC1 feed')


def _advance_cc1_tool_stn(unit, lane, extruder, slot, tool_stn):
    """Native ACE transport; confirm the gear push before the remaining E move."""
    speed = extruder.tool_load_speed
    if not all(math.isfinite(x) for x in (speed, tool_stn, unit.load_gear_push,
                                         unit.max_feed_speed)) or min(speed, tool_stn, unit.max_feed_speed) <= 0 or unit.load_gear_push < 0:
        raise ValueError('invalid gear push geometry or speed')
    # Native ACE2 serial encoder truncates distance and speed to integer mm.
    push = int(min(unit.load_gear_push, tool_stn))
    rate = int(min(speed, unit.max_feed_speed))
    if push and rate < 1:
        raise ValueError('gear push speed below native ACE2 wire resolution')
    ace = unit._ace
    serial = ace._serial if ace is not None else None

    # Only replace the native short-move exception path. Longer configured
    # pushes retain the original waiter and its original completion checks.
    short = bool(push and push / min(rate, ACE2_MAX_SPEED) <= 2.0)
    reactor = unit.afc.reactor
    watch = None
    from extras.AFC_ACE2 import ACETimeoutError

    def classify(status):
        """Strict idle, target-only feeding, or verified non-idle transition."""
        if not isinstance(status, dict):
            raise ValueError('invalid gear push CMD6')
        slots = status.get('slots')
        if (not isinstance(slots, list) or len(slots) != 4
                or any(not isinstance(r, dict) for r in slots)):
            raise ValueError('invalid gear push CMD6 slots')
        for i, r in enumerate(slots):
            for k in ('status', 'slot_status'):
                v = r.get(k)
                if isinstance(v, str) and v.endswith('_error'):
                    raise ValueError(f'gear push firmware error slot {i}: {v}')
            if (r.get('index') != i or r.get('status') not in ('ready', 'empty')
                    or (i == slot and r.get('status') != 'ready')
                    or r.get('slot_status') not in (('ready', 'feeding') if i == slot else ('ready',))):
                raise ValueError('unexpected gear push slot state')
        if status.get('feed_assist_count') != 0:
            raise ValueError('unexpected gear push firmware assist')
        if (status.get('status') == 'ready' and slots[slot]['slot_status'] == 'ready'
                and status.get(EJECT_STATUS_KEY) is True):
            return 'idle'
        if status.get('status') == 'busy' and slots[slot]['slot_status'] == 'feeding':
            return 'feeding'
        # Observed on ACE2 after a short feed: the native mapping is READY,
        # but the strictly decoded raw global work field is BUSY (08 02).
        # All slots must be stationary and the raw live-status flag verified.
        # Do not turn this into idle, even if the native mapping says ready.
        diag = status.get(INITIAL_DIAG_KEY)
        if (status.get('status') in ('ready', 'busy')
                and slots[slot]['slot_status'] == 'ready'
                and status.get(EJECT_STATUS_KEY) is not True
                and status.get(EJECT_LIVE_KEY) is True
                and isinstance(diag, str)
                and diag.startswith('CMD6 busy or assist not confirmed stopped; CMD6=0802')):
            return 'transition'
        raise ValueError('unverified gear push CMD6 state')

    def observe(response):
        # Called before native routing consumes pending/async request IDs.
        # Scope to this transport and to requests issued after the baseline.
        # The bounded sequence window also handles the 16-bit wire ID wrap.
        if (not isinstance(response, dict) or response.get('_cmd') != 6
                or unit._ace is not ace or ace._serial is not serial):
            return
        rid = response.get('id')
        if type(rid) is not int or not 0 <= rid <= 0xffff:
            return
        span = ace._next_request_id - watch['start']
        ordinal = (rid - watch['start']) & 0xffff
        if not 0 <= ordinal < span < 32768:
            return
        pending = rid in ace._pending
        matched = (ace._pending_cmd.get(rid) == 6 if pending else
                   rid in ace._async_ids and ace._quiet_request_methods.get(rid) == 'get_status')
        if not matched:
            # An expired/unmatched current-window reply cannot prove readiness.
            # A reported error is still a reason not to continue a move.
            if response.get('code') != 0 or any(
                    isinstance(r, dict) and any(isinstance(r.get(k), str)
                    and r[k].endswith('_error') for k in ('status', 'slot_status'))
                    for r in (response.get('result') or {}).get('slots', [])):
                watch['error'] = watch['error'] or 'late gear push status error'
            return
        if response.get('code') != 0:
            raise ValueError('gear push CMD6 rejected')
        state = classify(response.get('result'))
        if ordinal > watch['ordinal']:
            if watch['settled'] and state != 'idle':
                raise ValueError('gear push motion resumed after idle')
            watch['ordinal'], watch['state'] = ordinal, state
            if state == 'feeding':
                watch['feeding_ordinal'] = ordinal
            if state == 'transition':
                watch['transitions'] += 1

    def extend_read_deadline():
        if watch is not None:
            now = reactor.monotonic()
            watch['deadline'] = min(watch['hard_deadline'],max(watch['deadline'],now+sum(_CC1_ACK_TIMEOUTS)+3.))
    def read_status(*,encoder=False):
        return _status_read(unit,ace,guard,encoder=encoder,on_timeout=extend_read_deadline)

    def wait_short_idle():
        # One live status in the normal case. If the ACE is still moving,
        # wait on existing heartbeat replies (reactor pauses send no requests).
        while True:
            state = classify(read_status())
            guard()
            if state == 'idle' and watch['state'] == 'idle':
                watch['settled'] = True
                if watch['transitions']:
                    unit.logger.info(f"CC1 gear push: {watch['transitions']} CMD6 transition(s); fresh idle confirmed")
                return
            # No extra polling loop. A subsequent matched idle heartbeat
            # (or newer matched status) wakes the loop for a fresh read.
            # If a newer idle reply already raced the direct read, wait for
            # another one rather than issuing a burst of immediate queries.
            minimum = watch['ordinal'] if watch['state'] == 'idle' else -1
            while watch['state'] != 'idle' or watch['ordinal'] <= minimum:
                guard()
                reactor.pause(min(watch['deadline'], reactor.monotonic() + .1))

    def guard(allow_assist=False):
        if (ace is None or serial is None or unit._ace is not ace or not ace.connected
                or ace._serial is not serial or unit.printer.is_shutdown()
                or not lane.hub_obj.state or not lane.get_toolhead_pre_sensor_state()):
            raise ValueError('gear push lost connection or filament sensor')
        if (set(unit._feed_assist_active) - ({slot} if allow_assist else set())
                or unit._rollback_assist_active):
            raise ValueError('explicit gear push requires inactive assist')
        if watch is not None:
            if watch['error'] is not None:
                raise ValueError(watch['error'])
            if unit._last_move_error is not None:
                raise ValueError('native ACE2 gear push error')
            if reactor.monotonic() >= watch['deadline']:
                raise ValueError('gear push completion timeout')

    def idle():
        guard()
        status = read_status()
        guard()
        slots = status.get('slots', [])
        if (len(slots) != 4 or status.get('status') != 'ready'
                or slots[slot].get('status') != 'ready'
                or any(r.get('slot_status') != 'ready' or r.get('status') not in ('ready', 'empty') for r in slots)):
            raise ValueError('ACE2 not idle or target filament absent at gear push')
        if short and classify(status) != 'idle':
            raise ValueError('gear push idle not verified')

    def row():
        guard()
        result = read_status(encoder=True)
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        rows = result[FEED_INFO_KEY]
        if short and not _valid_encoder_rows(rows):
            raise ValueError('invalid gear push CMD76')
        return dict(rows[slot]) if short else rows[slot]

    def start_short_push(baseline):
        # Short moves use the same ACK timeout sequence as free transport.
        # Do not issue E until an ACE start has been positively acknowledged.
        recovery_deadline = None
        for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
            guard()
            if attempt and not unit._operation_active:
                raise ValueError('gear push operation ownership lost')
            request_id = ace._next_request_id & 0xffff
            try:
                ace.send_command('feed_filament',
                    {'index': slot, 'length': push, 'speed': rate}, timeout=timeout)
            except ACETimeoutError:
                # No extruder move has been queued. STOP on the original
                # connection before examining the last per-command counters.
                watch['retired_start_ids'].add(request_id)
                if recovery_deadline is None:
                    recovery_deadline = reactor.monotonic() + 60.
                watch['deadline'] = min(watch['hard_deadline'],recovery_deadline)
                guard()
                unit.logger.debug(f'CC1 gear push start ACK timeout={timeout:g}s; '
                                  'STOP and measure before retry', only_debug=True)
                # A confirmed STOP is an ordering boundary. A lost STOP ACK
                # is recoverable only after two fresh verified idle states.
                _cc1_stop_verified(unit,ace,slot,'stop_feed_filament',guard,
                    lambda: classify(read_status()) == 'idle')
                wait_short_idle()
                first = row()
                reactor.pause(reactor.monotonic() + .1)
                second = row()
                idle()
                guard()
                if not unit._operation_active:
                    raise ValueError('gear push operation ownership lost')
                # An unchanged row is not generally evidence of no motion.
                # The old encoder distance must be impossible for this short
                # command (including the existing +2 mm encoder tolerance).
                # E.g. 820 mm before/after an 8 mm start timeout. Motion or
                # a late ACK, even with repeated counters, forbids replay.
                if (first != baseline or second != baseline
                        or not (baseline['decoder'] > push+2 or baseline['decoder'] < 0
                                or baseline['length'] > push+1)
                        or watch['feeding_ordinal'] >= 0
                        or watch['state'] != 'idle' or not watch['settled']):
                    raise ValueError('gear push ACK lost; ACE-only motion or ambiguous '
                                     f'position (before encoder={baseline["decoder"]}, '
                                     f'after motor={second["length"]}, '
                                     f'encoder={second["decoder"]}); no automatic replay')
                if attempt + 1 == len(_CC1_ACK_TIMEOUTS):
                    raise ValueError('gear push start ACK retries exhausted')
                unit.logger.debug(f'CC1 gear push: no new transport confirmed; '
                                  f'retry {attempt+2}/{len(_CC1_ACK_TIMEOUTS)}, '
                                  f'ACK timeout={_CC1_ACK_TIMEOUTS[attempt+1]:g}s',
                                  only_debug=True)
                # Same baseline, fresh request window. Keep expired start IDs
                # to reject delayed replies even during a subsequent attempt.
                watch.update(start=ace._next_request_id, ordinal=-1,
                             state=None, settled=False, transitions=0,
                             feeding_ordinal=-1)
            else:
                guard()
                if recovery_deadline is not None:
                    if not unit._operation_active:
                        raise ValueError('gear push operation ownership lost')
                    unit.logger.debug(f'CC1 gear push start recovered after {attempt+1} attempts',
                                      only_debug=True)
                return
        raise ValueError('gear push start ACK retries exhausted')

    guard()
    if push:
        if not unit._wait_for_ace_ready():
            raise ValueError('ACE2 not ready for gear push')
        idle()
    measured = 0
    lane.activate_toolhead_extruder()
    if push:
        guard()
        attempted = False
        try:
            if short:
                baseline = row()
                # Retain exact instance attribute semantics on restoration.
                original_handler = ace._handle_response
                had_instance_handler = '_handle_response' in vars(ace)
                instance_handler = vars(ace).get('_handle_response')
                # No status request is made between the ACK and the E move.
                unit._last_move_error = None
                watch = dict(start=ace._next_request_id, ordinal=-1,
                             state=None, error=None, settled=False, transitions=0,
                             feeding_ordinal=-1, retired_start_ids=set(),
                             deadline=reactor.monotonic() + 15.0 + 1.5 * push / rate,
                             hard_deadline=reactor.monotonic() + 75.0 + 1.5 * push / rate)

                def monitored_response(response):
                    try:
                        if watch is not None and watch['error'] is None:
                            # A late reply for an expired start is evidence
                            # against treating that attempt as never executed.
                            if (isinstance(response, dict) and response.get('_cmd') == 8
                                    and response.get('id') in watch['retired_start_ids']):
                                raise ValueError('late gear push start reply after timeout')
                            observe(response)
                    except Exception as exc:
                        # Never interrupt native response dispatch. Latch and
                        # reject outside the serial receive callback.
                        watch['error'] = 'gear push status observation: ' + str(exc)
                    return original_handler(response)

                ace._handle_response = monitored_response
            try:
                # Start ACE first, as in 2.8.27. A refused start must not queue E.
                attempted = True
                if not short:
                    ace.feed_filament(slot, push, rate)
                else:
                    start_short_push(baseline)
                guard()
                # Native ACK first, then E without a blocking status read.
                unit.afc.move_e_pos(push, rate, 'CC1 gear push', wait_tool=True)
                guard()
                if short:
                    wait_short_idle()
                else:
                    if not unit._wait_for_feed_complete(slot, push, rate) or unit._last_move_error is not None:
                        raise ValueError('gear push not confirmed by native waiter')
                    idle()
                first = row()
                reactor.pause(reactor.monotonic() + .1)
                second = row()
                idle()
                # The encoder establishes travel; the motor is a diagnostic
                # and an upper safety ceiling. Repeated full rows require
                # independent ordered target-motion/idle evidence already seen
                # by the existing monitor, not another request or motor push.
                if short:
                    observed = (watch['feeding_ordinal'] >= 0
                                and watch['ordinal'] > watch['feeding_ordinal']
                                and watch['state'] == 'idle' and watch['settled'])
                    if not observed and (first == baseline or second == baseline):
                        raise ValueError('gear push encoder freshness ambiguous')
                # Both stopped samples must independently be plausible. Allow
                # one mm encoder quantization/settling; use the latest sample.
                # Never credit a zero/negative or out-of-range encoder reading.
                for r in (first, second):
                    m, e = r['length'], r['decoder']
                    if not (math.isfinite(e) and e > 0 and abs(e-push) <= 2):
                        raise ValueError('gear push encoder travel unconfirmed')
                    if not (math.isfinite(m) and 0 <= m <= push+1):
                        raise ValueError('gear push motor safety limit')
                if ((not short and first != second)
                        or abs(first['decoder']-second['decoder']) > 1):
                    raise ValueError('gear push encoder travel unconfirmed')
                m, measured = second['length'], second['decoder']
                if m != measured or first != second:
                    unit.logger.debug(f'CC1 gear push encoder accepted: motor={m}, '
                                      f'encoder={measured}, request={push}')
                if short:
                    unit.logger.debug(f'CC1 gear push direct confirmation: slot {slot}, '
                                      f'motor={m}, encoder={measured}')
            finally:
                if watch is not None:
                    watch = None
                    if had_instance_handler:
                        ace._handle_response = instance_handler
                    else:
                        del ace._handle_response
        except Exception:
            if attempted and unit._ace is ace and ace.connected and ace._serial is serial:
                unit._stop_feed_at_sensor(slot)
            raise
    remaining = tool_stn - measured
    guard()
    assist_requested = unit._use_feed_assist(lane)
    try:
        # The finite synchronous push is finished. Native assist now supports
        # the remaining extruder travel, as in Hybrid 2.8.27.
        if assist_requested:
            _cc1_start_load_assist(unit,lane,slot,lambda: guard(allow_assist=True))
        guard(allow_assist=assist_requested)
        if remaining > 0:
            unit.afc.move_e_pos(remaining, speed, 'tool stn', wait_tool=True)
        guard(allow_assist=assist_requested)
    except Exception:
        if assist_requested:
            unit._assist_suppressed.add(slot)
            if unit._ace is ace and ace.connected and ace._serial is serial:
                # Stop even when START's outcome was uncertain.
                try:
                    ace.stop_feed_assist_sync(slot)
                    unit._feed_assist_active.discard(slot)
                except Exception:
                    unit.logger.error('CC1 gear handoff: assist stop unconfirmed')
        raise


def bind_load_preview(unit, overshoot=300., reserve=50.):
    """Offline-only hook; keep native outer sequence and native transport."""
    if unit.type != 'ACE2' or getattr(unit, '_cc1_load_preview_bound', False):
        raise ValueError('CC1 load preview requires unmodified ACE2 unit binding')
    install_decoder(unit)

    def inner(self, lane, extruder, load_to_gears=False, *, gcmd):
        try:
            # Validate before the first physical command.
            bowden_phases(lane.hub_obj.afc_bowden_length, self.load_approach_length,
                          reserve, self.feed_speed, self.load_approach_speed)
            ace = self._ace
            serial = ace._serial if ace is not None else None
            slot=self._get_slot(lane.name)
            def boundary(hub_occupied,tool_occupied):
                if (self.printer.is_shutdown() or not self._operation_active
                        or type(lane.hub_obj.state) not in (bool,int) or lane.hub_obj.state != hub_occupied
                        or type(lane.get_toolhead_pre_sensor_state()) not in (bool,int)
                        or lane.get_toolhead_pre_sensor_state()!=tool_occupied
                        or self._feed_assist_active or self._rollback_assist_active):
                    raise ValueError('CC1 stationary load boundary changed')
            if not _encoder_connection(self,ace,serial):
                serial=_cc1_boundary_connection(self,ace,serial,lambda:boundary(False,False),slot)
            _home_hub(self, lane, overshoot, adaptive=True)
            if not _encoder_connection(self,ace,serial):
                serial=_cc1_boundary_connection(self,ace,serial,lambda:boundary(True,False),slot)
            self._hub_load_suppressed.discard(lane.name)
            buffer_obj = lane.buffer_obj
            if buffer_obj is not None and hasattr(buffer_obj, 'enable_advance_latch'):
                buffer_obj.enable_advance_latch()
            _feed_bowden(self, lane, reserve)
            serial=ace._serial  # completed Bowden phase used its own live baseline
            lane.loaded_to_hub = True
            self._set_hub_state(lane, True)
            slot = self._get_slot(lane.name)
            gate = getattr(self, "_cc1_preheat_gate", None)
            if gate is not None:
                gate(lane, extruder, gcmd)
            if not _encoder_connection(self,ace,serial):
                serial=_cc1_boundary_connection(self,ace,serial,lambda:boundary(True,True),slot)
            tool_stn = extruder.tool_stn or 0
            if tool_stn > 0 and not load_to_gears:
                _advance_cc1_tool_stn(self, lane, extruder, slot, tool_stn)
                self._log_delta('ACE load: tool_stn to nozzle')
            elif self._use_feed_assist(lane):
                _cc1_start_load_assist(self,lane,slot,lambda: None)
            self._log_delta('ACE load transport complete')
            return True
        except Exception as exc:
            self.afc.error.handle_lane_failure(lane, 'CC1 load: ' + str(exc),
                pause=self.afc.function.in_print(), gcmd=gcmd)
            return False

    unit._ace_load_inner = MethodType(inner, unit)
    unit._cc1_load_preview_bound = True


def bind_parallel_heat_preview(unit):
    """Explicit offline binding after the CC1 load hook; native heat policy."""
    if not getattr(unit, '_cc1_load_preview_bound', False) or getattr(unit, '_cc1_heat_preview_bound', False):
        raise ValueError('parallel heat requires a single existing CC1 load binding')
    afc = unit.afc
    sequence = afc.load_sequence
    scope = None

    def manual():
        return not (afc.function.in_print() or afc.function.is_printing()
                    or afc.function.is_paused() or unit.printer.is_shutdown())

    def gate(lane, extruder, gcmd):
        if scope is None:
            return
        if scope[:3] != (lane, extruder, gcmd) or len(scope) != 6:
            raise ValueError('parallel heat scope mismatch')
        heater, target, deadline = scope[3:]
        while True:
            if (not manual() or extruder.toolhead_extruder.get_heater() is not heater
                    or afc.toolhead.get_extruder().get_heater() is not heater
                    or heater.target_temp != target or heater.cold_extrude is not False):
                raise ValueError('parallel heat changed or cancelled')
            now = afc.reactor.monotonic()
            actual, _ = heater.get_temp(now)
            if not math.isfinite(actual):
                raise ValueError('invalid measured heater temperature')
            if now >= deadline:
                raise ValueError('parallel heat timeout')
            if actual >= target - afc.temp_wait_tolerance and heater.can_extrude:
                return
            afc.reactor.pause(min(deadline, now + .25))

    def parallel(lane, hub, extruder, load_to_gears=False, *, gcmd):
        nonlocal scope
        if scope is not None:
            raise ValueError('nested load during parallel heat')
        if (lane.unit_obj is not unit or load_to_gears or lane.custom_load_cmd
                or not manual() or unit._operation_active):
            return sequence(lane, hub, extruder, load_to_gears, gcmd=gcmd)
        th = extruder.toolhead_extruder
        heater = th.get_heater()
        if (th is not afc.toolhead.get_extruder() or heater.cold_extrude is not False
                or not math.isfinite(afc.temp_wait_tolerance) or afc.temp_wait_tolerance < 0):
            return sequence(lane, hub, extruder, load_to_gears, gcmd=gcmd)
        check = afc._check_extruder_temp
        scope = (lane, extruder, gcmd)

        def start(candidate, no_wait=False):
            # Native load_sequence calls this after its pre-load macro.
            nonlocal scope
            if candidate is not lane or no_wait or not manual() or len(scope) != 3:
                raise ValueError('unexpected parallel heat temperature check')
            afc._check_extruder_temp = check
            result = check(candidate, no_wait=True)
            target = heater.target_temp
            if (not math.isfinite(target) or target < heater.min_extrude_temp
                    or target <= 0 or heater.cold_extrude is not False):
                raise ValueError('invalid native parallel heat target')
            scope += (heater, target, afc.reactor.monotonic() + 300.)
            return False  # native log must not claim heating is done yet

        afc._check_extruder_temp = start
        try:
            return sequence(lane, hub, extruder, load_to_gears, gcmd=gcmd)
        finally:
            if afc._check_extruder_temp is start:
                afc._check_extruder_temp = check
            scope = None

    afc.load_sequence = parallel
    unit._cc1_preheat_gate = gate
    unit._cc1_heat_preview_bound = True


def bowden_phases(bowden, margin, reserve, fast_speed, slow_speed):
    """CC1 reference geometry, using native margin and speed settings."""
    if (not all(math.isfinite(x) for x in (bowden, margin, reserve, fast_speed, slow_speed))
            or bowden <= 0 or min(margin, reserve) < 0 or min(fast_speed, slow_speed) <= 0):
        raise ValueError('invalid CC1 Bowden geometry')
    fast = max(0., bowden - margin)
    slow = min(bowden, margin) + reserve
    return tuple((d, v) for d, v in ((fast, fast_speed), (slow, slow_speed)) if d >= 1.)


def load_slip_distance(samples, *, target=None):
    """One bounded correction of missing encoder travel after normal exhaustion.

    Samples are (requested motor limit, motor, positive encoder). Keep the
    existing slip permission (5..300 mm, >5%) separate from the position
    calculation. Never extend the correction ceiling or retry uncertain motion.
    """
    if not samples:
        return 0
    motor = encoder = requested = 0
    for sample in samples:
        if sample is None:
            return 0
        cap, m, e = sample
        if (not all(math.isfinite(x) for x in sample) or cap <= 0
                or not (0 < m <= cap + 10 and 5 <= e)
                or abs(m-cap) > 10):
            return 0
        motor += m
        encoder += e
        requested += cap
    # Aggregate encoder position, not each individual motor command,
    # determines whether any forward path remains.
    slip = motor - encoder
    remaining = (requested if target is None else target) - encoder
    if not (math.isfinite(remaining) and 5 <= remaining <= 300
            and 5 <= slip <= 300 and slip / motor > .05):
        return 0
    return remaining


def bowden_calibration_estimate(samples, limit):
    """Reference 2.8.27 measurement review; no configuration write or motion.

    Samples are settled (positive encoder mm, positive motor mm) pairs
    measured from physical hub to toolhead. Caller verifies sensors, stop
    and connection before supplying them.
    """
    if not 50 <= limit <= 3000 or not math.isfinite(limit) or not 1 <= len(samples) <= 5:
        raise ValueError('invalid calibration sample count or search limit')
    for encoder, motor in samples:
        if not (math.isfinite(encoder) and math.isfinite(motor) and
                1 <= encoder <= limit + 10 and 1 <= motor <= limit + 10):
            raise ValueError('invalid calibration encoder/motor distance')
    estimates = [encoder for encoder, motor in samples]
    spread = max(estimates) - min(estimates)
    # Only the encoder repeatability decides the measured path. Motor values
    # remain diagnostics and are validated as finite bounded observations.
    # Firmware errors, unconfirmed stops and unsafe parking already abort motion.
    if spread > 20:
        return {'state': 'inconsistent', 'spread': spread}
    return {'state': 'ready', 'spread': spread,
            'proposed': int(f'{sum(estimates)/len(estimates):.0f}')}


def park_calibration_preview(unit, lane, overshoot):
    """One unloaded lane, inside an already acquired native operation.

    No G-code registration or AFC state writes; caller must own the operation.
    Reuses normal hub homing and the retract/park portion of adaptive unload.
    """
    if (unit.type != 'ACE2' or not unit._operation_active
            or unit.afc.function.in_print() or lane.extruder_obj.lane_loaded
            or lane.tool_loaded):
        raise ValueError('park calibration requires unloaded idle operation')
    hub = lane.hub_obj
    if not hub or not (1 <= hub.hub_clear_move_dis < lane.dist_hub
                        and 0 < unit.retract_speed <= 100
                        and 0 < hub.afc_bowden_length
                        and 0 < hub.afc_unload_bowden_length):
        raise ValueError('invalid calibration geometry')
    install_decoder(unit)
    ace = unit._ace
    serial = ace._serial if ace else None
    _home_hub(unit, lane, overshoot)
    if unit._ace is not ace or not ace.connected or ace._serial is not serial:
        raise ValueError('connection changed between homing and parking')
    return _adaptive_transport(unit, lane, lane.extruder_obj, None, None, park_only=True)


def bowden_calibration_preview(unit, lane, overshoot, samples=3, limit=None, *, progress=None):
    """Measure hub-to-toolhead, park after each sample; offline only."""
    hub = lane.hub_obj
    if (unit.type != 'ACE2' or not unit._operation_active
            or unit.afc.function.in_print() or lane.extruder_obj.lane_loaded
            or lane.tool_loaded or not hub or not hub.switch_pin or hub.is_virtual_pin()
            or hub.state or lane.get_toolhead_pre_sensor_state()
            or unit._feed_assist_active or unit._rollback_assist_active):
        raise ValueError('calibration requires unloaded idle operation and clear sensors')
    if limit is None:
        limit = max(100, int(hub.afc_bowden_length + 300))
    if (type(samples) is not int or not 1 <= samples <= 5 or type(limit) is not int
            or not 50 <= limit <= 3000 or not 0 < unit.load_approach_speed <= 100
            or not 0 < unit.retract_speed <= 100 or not 1 <= hub.hub_clear_move_dis < lane.dist_hub):
        raise ValueError('invalid calibration geometry or sample count')
    install_decoder(unit)
    ace = unit._ace
    serial = ace._serial if ace else None
    def guard():
        if (not serial or unit._ace is not ace or not ace.connected or ace._serial is not serial
                or unit.printer.is_shutdown() or not unit._operation_active):
            raise ValueError('calibration operation or connection changed')
    guard()
    # CMD76 is valid only after an acknowledged movement on the target lane.
    rows = []
    for index in range(samples):
        guard()
        if progress is not None:
            progress(lane.name, index+1, samples)
        _home_hub(unit, lane, overshoot)
        guard()
        measurement = _feed_bowden(unit, lane, 0, measurement_limit=limit)
        guard()
        _adaptive_transport(unit, lane, lane.extruder_obj, None, None,
                            park_only=True, calibration_limit=limit)
        guard()
        rows.append(measurement)
    return {'rows': rows, **bowden_calibration_estimate(rows, limit)}


def _calibration_check_path(unit, ace, serial, loaded=None):
    afc = unit.afc
    if not ace or not serial:
        raise ValueError("ACE2 disconnected")
    allowed_assist = {unit._get_slot(loaded)} if loaded is not None else set()
    if (unit._ace is not ace or not ace.connected or ace._serial is not serial
            or unit.printer.is_shutdown() or afc.function.in_print()
            or afc.function.is_paused() or afc.current != loaded
            or afc.error_state or afc.in_toolchange or afc.get_bypass_state()
            or set(unit._feed_assist_active) - allowed_assist or unit._rollback_assist_active):
        raise ValueError('calibration requires healthy unloaded idle AFC')
    if any(not l.hub_obj or not l.hub_obj.switch_pin or l.hub_obj.is_virtual_pin()
           or bool(l.tool_loaded) != (l.name == loaded)
           or l.extruder_obj.lane_loaded != loaded
           or bool(l.hub_obj.state) != (loaded is not None)
           or bool(l.get_toolhead_pre_sensor_state()) != (loaded is not None)
           for l in unit.lanes.values()):
        raise ValueError('shared path not clear')


def _slot_operation_path(unit, ace, serial, loaded=None, *, runout_lane=None):
    """Independent, not-tool-loaded slot: preserve the currently tooled lane.

    Printing/paused are not path changes. An assist on the actual loaded lane
    is legitimate. Keep the physical path/ownership checks from calibration;
    never permit a second explicit transport or rollback assist here.
    """
    afc = unit.afc
    if not ace or not serial:
        raise ValueError('ACE2 disconnected')
    allowed = {unit._get_slot(loaded)} if loaded is not None else set()
    if (unit._ace is not ace or not ace.connected or ace._serial is not serial
            or unit.printer.is_shutdown() or afc.current != loaded
            or (afc.error_state and not afc.function.is_paused())
            or (afc.in_toolchange and not (runout_lane is not None and loaded is None
                and _cc1_runout_unload(unit, runout_lane))) or afc.get_bypass_state()
            or set(unit._feed_assist_active) - allowed or unit._rollback_assist_active):
        raise ValueError('independent slot requires unchanged shared path and no competing transport')
    if any(not l.hub_obj or not l.hub_obj.switch_pin or l.hub_obj.is_virtual_pin()
           or bool(l.tool_loaded) != (l.name == loaded)
           or l.extruder_obj.lane_loaded != loaded
           or type(l.hub_obj.state) not in (bool, int) or l.hub_obj.state not in (0,1)
           or type(l.get_toolhead_pre_sensor_state()) not in (bool,int)
           or l.get_toolhead_pre_sensor_state() not in (0,1)
           or bool(l.hub_obj.state) != (loaded is not None)
           or bool(l.get_toolhead_pre_sensor_state()) != (loaded is not None)
           for l in unit.lanes.values()):
        raise ValueError('shared path not confirmed')


def _eject_check_path(unit, ace, serial, loaded=None, *, lane=None):
    # Match the PUBLIC native cmd_LANE_UNLOAD guard. A normal paused print
    # is not "printing" according to AFC_functions.is_printing().
    if unit.afc.function.is_printing() and not (lane is not None and loaded is None
            and _cc1_runout_unload(unit, lane)):
        raise ValueError('Cannot eject lane while printer is printing')
    _slot_operation_path(unit, ace, serial, loaded, runout_lane=lane)


def _stationary_target(status, slot, loaded_slot=None):
    """Use a verified CMD6 at rest, scoped to the slot being transported.

    A different, physically tooled slot may remain in native Feed Assist.
    No assumption about its encoder counters or its motor being stationary.
    Existing strict decoder markers still reject padded/malformed status.
    """
    if not isinstance(status, dict) or status.get('status') != 'ready':
        return False
    rows = status.get('slots', [])
    if (len(rows) != 4 or any(r.get('index') != i or r.get('status') not in ('ready','empty')
             or r.get('slot_status') not in (('ready','assisting') if i == loaded_slot and i != slot else ('ready',))
             for i,r in enumerate(rows))):
        return False
    count = status.get('feed_assist_count')
    if status.get(INITIAL_IDLE_KEY) is True or status.get(EJECT_STATUS_KEY) is True:
        return count == 0 and all(r['slot_status'] == 'ready' for r in rows)
    # CMD6 field 7 is a running assist counter, not a count of active
    # motors. During a live print it grows with the single tooled slot
    # still assisting (hardware trace: 21, 25, 28, 29, 44). The verified
    # slot records above, not that counter, determine which motor moves.
    return (loaded_slot is not None and loaded_slot != slot and status.get(INITIAL_STATUS_KEY) is True
            and rows[loaded_slot]['status'] == 'ready'
            and rows[loaded_slot]['slot_status'] == 'assisting')

def _calibration_present_lanes(unit, ace, serial, loaded=None, *, allow_loaded_assist=False):
    _calibration_check_path(unit, ace, serial, loaded)
    status = ace.get_status(timeout=2.)
    _calibration_check_path(unit, ace, serial, loaded)
    slots = status.get('slots', [])
    # Bypass may hand the currently loaded lane to native TOOL_UNLOAD with
    # feed assist still armed. All other slots and the post-unload check
    # retain the existing idle requirements. Calibration uses the default.
    assist_slot = unit._get_slot(loaded) if allow_loaded_assist and loaded is not None else None
    if (len(slots) != 4 or status.get('status') != 'ready'
            or any(r.get('slot_status') not in (('ready', 'assisting') if i == assist_slot else ('ready',))
                   or r.get('status') not in ('ready','empty') for i, r in enumerate(slots))):
        raise ValueError('ACE2 not idle')
    return [name for name in unit.lanes if slots[unit._get_slot(name)]['status'] == 'ready']


def bypass_preview(unit, gcmd):
    """Serialized panel request; native sensor owns the bypass state."""
    afc = unit.afc
    if (unit.type != 'ACE2' or unit._operation_active or not unit.lanes
            or set(unit.lanes) != set(afc.lanes) or len(afc.tools) != 1
            or any(afc.lanes[n] is not l for n, l in unit.lanes.items())
            or unit.printer.is_shutdown() or afc.function.in_print()
            or afc.function.is_paused() or afc.function.is_printing(check_movement=True)
            or afc.error_state or afc.in_toolchange
            or getattr(afc, 'next_lane_load', None) is not None):
        raise ValueError('requires idle healthy single ACE2 and single toolhead')
    if not afc.bypass or 'virtual' not in afc.bypass.name:
        raise ValueError('hardware bypass cannot be switched by this command')
    active = bool(afc.get_bypass_state())
    enable = bool(gcmd.get_int('ENABLE', int(not active), minval=0, maxval=1))
    expected = gcmd.get('EXPECT_LANE', None)
    loaded = afc.current
    if expected is not None and (not enable or active or expected != (loaded or 'NONE')):
        raise ValueError('confirmed lane changed; confirm again')
    if active == enable:
        return
    if not enable:
        if loaded is not None or any(l.tool_loaded or l.extruder_obj.lane_loaded
                or not l.hub_obj or not l.hub_obj.switch_pin or l.hub_obj.is_virtual_pin()
                or l.hub_obj.state or l.get_toolhead_pre_sensor_state()
                for l in unit.lanes.values()):
            raise ValueError('remove bypass filament before switching off')
    else:
        ace = unit._ace
        serial = ace._serial if ace else None
        if loaded is not None and (loaded not in unit.lanes
                or getattr(unit.lanes[loaded], 'custom_unload_cmd', None)):
            raise ValueError('unsupported loaded lane or custom unload')
        present = _calibration_present_lanes(unit, ace, serial, loaded, allow_loaded_assist=True)
        if loaded is not None:
            if loaded not in present:
                raise ValueError('loaded filament missing from ACE')
            afc.run_script(f'TOOL_UNLOAD LANE={loaded}', gcmd=gcmd)
            if unit._operation_active:
                raise ValueError('native unload not completed')
            afc.toolhead.wait_moves()
            if loaded not in _calibration_present_lanes(unit, ace, serial):
                raise ValueError('unloaded filament missing from ACE')
            if not unit.lanes[loaded].loaded_to_hub:
                raise ValueError('native parking not confirmed')
        else:
            _calibration_check_path(unit, ace, serial)
    afc.run_script(f'SET_FILAMENT_SENSOR SENSOR=virtual_bypass ENABLE={int(enable)}', gcmd=gcmd)
    if bool(afc.get_bypass_state()) != enable:
        raise ValueError('native bypass switch not confirmed')
    gcmd.respond_info('Bypass on' if enable else 'Bypass off')


def confirm_manual_park(unit, name):
    """Healthy unloaded path only. Operator confirms actual park position."""
    afc = unit.afc
    if (unit.type != 'ACE2' or unit._operation_active or name not in unit.lanes
            or set(unit.lanes) != set(afc.lanes) or len(afc.tools) != 1
            or any(afc.lanes[n] is not l for n, l in unit.lanes.items())
            or afc.function.is_printing(check_movement=True)
            or getattr(afc, 'next_lane_load', None) is not None):
        raise ValueError('requires idle single ACE2 and single toolhead')
    ace = unit._ace
    serial = ace._serial if ace else None
    lane = unit.lanes[name]
    def check_clear():
        # Native AFC can expose a bool or an integer GPIO state. Unknown
        # values must not be interpreted as a clear physical sensor.
        def known_clear(value):
            return type(value) in (bool, int) and value == 0
        if any(not known_clear(l.hub_obj.state)
               or not known_clear(l.get_toolhead_pre_sensor_state())
               for l in unit.lanes.values()):
            raise ValueError('physical sensor clearance not confirmed')
        if getattr(afc, 'position_saved', False):
            raise ValueError('saved AFC position requires recovery')
    _calibration_check_path(unit, ace, serial)
    check_clear()
    with unit._operation():
        if eject_release_sample(unit, lane, ace, serial) != 'occupied':
            raise ValueError('internal filament presence not confirmed')
        check_clear()
        if afc.function.is_printing(check_movement=True) or getattr(afc, 'next_lane_load', None) is not None:
            raise ValueError('AFC state changed')
        unit._set_hub_state(lane, False)
        lane.loaded_to_hub = True
        unit._hub_load_suppressed.add(name)
        afc.save_vars()


def recover_manual_park(unit, name, gcmd):
    """Explicit cancelled-job recovery. No feed, retract, insert or removal callbacks.

    Use the native operation gate; accept only this lane's abandoned ownership.
    Validate live CMD6/73 before changing AFC state. Do not set lane NONE (native
    ACE treats that as a new insertion and clears spool metadata on its next poll).
    """
    from extras.AFC_lane import AFCLaneState
    afc = unit.afc
    if (unit.type != 'ACE2' or unit._operation_active or name not in unit.lanes
            or len(unit.lanes) != 4 or set(unit.lanes) != set(afc.lanes)
            or any(afc.lanes[n] is not l for n, l in unit.lanes.items())
            or len(afc.tools) != 1 or len(afc.units) != 1
            or not afc.prep_done
            or {unit._get_slot(n) for n in unit.lanes} != set(range(4))):
        raise ValueError('recovery requires idle prepared single ACE2 and toolhead')
    lane = unit.lanes[name]
    extruder = lane.extruder_obj
    ace = unit._ace
    serial = ace._serial if ace else None
    slot = unit._get_slot(name)
    def clear(value):
        return type(value) in (bool, int) and value == 0
    def guard(owned):
        if (unit._operation_active != owned or not _encoder_connection(unit, ace, serial)
                or not afc.prep_done or unit.printer.is_shutdown() or afc.function.in_print()
                or afc.function.is_paused() or afc.function.is_printing(check_movement=True)
                or afc.get_bypass_state() or afc.next_lane_load is not None
                or afc.current_state not in ('Idle', 'Error')
                or afc.current not in (None, name)
                or afc.current_loading not in (None, name)
                or not lane.prep_state or not lane._afc_prep_done
                or set(unit._feed_assist_active) - {slot}
                or set(unit._rollback_assist_active) - {slot}):
            raise ValueError('recovery requires cancelled idle job and matching lane')
        if (list(afc.tools.values()) != [extruder] or extruder.lane_loaded not in (None, name)
                or not extruder.tool_start or extruder.tool_start in ('buffer', 'virtual')
                or extruder.tool_end or extruder.tool_sensor_after_extruder != 0
                or any(l.extruder_obj is not extruder or (l is not lane and l.tool_loaded)
                       or not l.hub_obj or l.hub_obj is not lane.hub_obj
                       or not l.hub_obj.switch_pin or l.hub_obj.is_virtual_pin()
                       or not clear(l.hub_obj.state) or not clear(l.get_toolhead_pre_sensor_state())
                       for l in unit.lanes.values())):
            raise ValueError('recovery requires physically clear shared path and matching ownership')
    def sample():
        guard(True)
        status = ace.get_status(timeout=2.)
        guard(True)
        rows = status.get('slots', [])
        if (len(rows) != 4 or status.get('status') != 'ready'
                or any(r.get('index') != i or r.get('status') not in ('ready','empty')
                       or r.get('slot_status') != 'ready'
                       for i,r in enumerate(rows))
                or rows[slot]['status'] != 'ready'):
            raise ValueError('recovery requires stationary ACE slots and inserted filament')
        if (status.get(EJECT_STATUS_KEY) is not True or status.get(EJECT_LIVE_KEY) is not True
                or status.get('feed_assist_count') != 0):
            raise ValueError('recovery ACE motor state unconfirmed')
        mask = ace.send_command('get_sensor_state', timeout=2.).get(SENSOR_MASK_KEY)
        guard(True)
        if (type(mask) is not int or not 0 <= mask < 1 << 17
                or not mask & (1 << (4*slot))
                or any(bool(mask & (1 << (4*i))) != (r['status'] == 'ready') for i,r in enumerate(rows))):
            raise ValueError('recovery insert sensor state unconfirmed')
    guard(False)
    with unit._operation():
        # Suppress the native watchdog before stopping assist. No automatic
        # release on failure; a confirmed later TOOL_LOAD enables it explicitly.
        unit._assist_suppressed.add(slot)
        # Targeted idempotent STOP, even if software assist tracking is stale.
        # Never clear ownership unless two fresh CMD6/73 samples confirm idle.
        ace.stop_feed_assist_sync(slot)
        unit._feed_assist_active.discard(slot)
        unit._rollback_assist_active.discard(slot)
        sample()
        afc.reactor.pause(afc.reactor.monotonic() + .2)
        sample()
        # Avoid set_tool_unloaded(), set_loaded(), handle_activate_extruder(),
        # runout/insert callbacks and their spool/material side effects.
        lane.unsync_to_extruder(update_current=False, gcmd=gcmd)
        # Stop local buffer/weight scheduling without a final weight update.
        if lane.buffer_obj is not None:
            lane.buffer_obj.disable_buffer()
        lane.espooler.disable_timer()
        lane.reactor.update_timer(lane.cb_update_weight, lane.reactor.NEVER)
        lane.past_extruder_position = -1
        lane.save_counter = -1
        guard(True)
        was_loaded = extruder.lane_loaded == name or lane.tool_loaded
        # No reactor yield between clearing ownership and marking LOADED.
        lane.tool_loaded = False
        # Equivalent logical UNSET_LANE_LOADED effect, deliberately without
        # native set_tool_unloaded() / lane_tool_unloaded() callbacks.
        if extruder.lane_loaded == name:
            extruder.lane_loaded = None
        if afc.current_loading == name:
            afc.current_loading = None
        lane.status = AFCLaneState.LOADED
        unit._set_hub_state(lane, False)
        lane.loaded_to_hub = True
        unit._hub_load_suppressed.add(name)
        # Native reset_failure changes only failure/pause/position flags.
        afc.error.reset_failure()
        # Only the active printing pointer is cleared; lane.spool_id is untouched.
        afc.save_vars()
        if was_loaded:
            afc.spool.set_active_spool(None)
        # Clear one displayed message only, as the native command does. Do not
        # discard unrelated queued warnings or perform RESUME/restore position.
        afc._get_message(clear=True)


def calibration_batch_preview(unit, names, overshoot, *, bowden=False, samples=3, limit=None, gcmd=None, progress=None):
    """Offline manual calibration coordinator. Reuses native operation and save.

    Optional native TOOL_UNLOAD for park commands; no config writes.
    Caller must serialize the eventual G-code entry point.
    """
    afc = unit.afc
    if (unit.type != 'ACE2' or unit._operation_active
            or not unit.lanes or set(unit.lanes) != set(afc.lanes)
            or any(afc.lanes[n] is not l for n, l in unit.lanes.items())
            or len({unit._get_slot(n) for n in unit.lanes}) != len(unit.lanes)
            or any(unit._get_slot(n) not in range(4) for n in unit.lanes)
            or len(afc.tools) != 1 or afc.function.is_printing(check_movement=True)):
        raise ValueError('calibration requires idle single ACE2 and single toolhead')
    ace = unit._ace
    if not ace or not ace.connected or ace._serial is None:
        raise ValueError('ACE2 disconnected')
    serial = ace._serial

    def check_path(loaded=None):
        return _calibration_check_path(unit, ace, serial, loaded)

    def present_lanes(loaded=None):
        return _calibration_present_lanes(unit, ace, serial, loaded)

    results = {}
    loaded = afc.current
    if loaded is not None and (bowden or gcmd is None or loaded not in unit.lanes
                              or getattr(afc, "next_lane_load", None) is not None):
        raise ValueError("unload toolhead before calibration")
    with unit._operation():
        present = present_lanes(loaded)
        selected = (present if isinstance(names, str) and names.upper() == 'ALL'
                    else names.split(',') if isinstance(names, str) else list(names))
        if not selected or len(set(selected)) != len(selected) or any(n not in present for n in selected):
            raise ValueError('invalid, duplicate or empty lane selection')
        if bowden and len(selected) != 1:
            raise ValueError('bowden calibration requires one lane')
        for name in selected:
            lane = unit.lanes[name]
            hub = lane.hub_obj
            if not (math.isfinite(overshoot) and overshoot >= 0
                    and math.isfinite(lane.dist_hub) and 1 <= hub.hub_clear_move_dis < lane.dist_hub
                    and 0 < unit.feed_speed <= ACE2_MAX_SPEED and 0 < unit.retract_speed <= ACE2_MAX_SPEED
                    and 0 < hub.afc_bowden_length and 0 < hub.afc_unload_bowden_length):
                raise ValueError('invalid calibration geometry')
    if loaded is not None:
        if loaded not in present:
            raise ValueError("loaded lane missing from ACE")
        # Native finish_unload clears its operation flag; do not nest it
        # inside a calibration operation. The synchronous G-code serializes
        # the hand-off. Reacquire the native context before the queue wait.
        check_path(loaded)
        afc.run_script(f"TOOL_UNLOAD LANE={loaded}", gcmd=gcmd)
        if unit._operation_active:
            raise ValueError("native unload operation not completed")
    with unit._operation():
        if loaded is not None:
            afc.toolhead.wait_moves()
            if set(selected) - set(present_lanes()):
                raise ValueError("selected filament lost during unload")
        for index, name in enumerate(selected):
            try:
                if name not in present_lanes():
                    raise ValueError('selected filament removed')
                lane = unit.lanes[name]
                if bowden:
                    if progress is None:
                        result = bowden_calibration_preview(unit, lane, overshoot, samples, limit)
                    else:
                        result = bowden_calibration_preview(unit, lane, overshoot, samples, limit, progress=progress)
                else:
                    if progress is not None:
                        progress(name, index+1, len(selected))
                    result = park_calibration_preview(unit, lane, overshoot)
                if name not in present_lanes():
                    raise ValueError('filament lost after parking')
                # Native staging bookkeeping, not a second position store.
                unit._set_hub_state(lane, False)
                lane.loaded_to_hub = True
                unit._hub_load_suppressed.add(name)
                afc.save_vars()
                results[name] = result
            except Exception as exc:
                raise ValueError(f'{name}: {exc}; completed: {", ".join(results) or "none"}') from exc
    return results


# Local configuration editing reused from Hybrid 2.8.27.
def _panel_settings_replace(raw, section, key, old, new, kind, allow_insert=False):
    """Change one local override or add a confirmed override after includes.

    Caller must verify the target section exists in the original effective
    configuration. Never touch included files or generated SAVE_CONFIG data.
    Returns (new bytes, 'local'|'new').
    """
    lines = raw.decode("utf-8").splitlines(keepends=True)
    header = re.compile(r"^\s*\[([^]\r\n]+)\]\s*(?:[#;].*)?$")
    option = re.compile(r"^(\s*" + re.escape(key) + r"\s*[:=]\s*)([^#;\r\n]+?)([ \t]*(?:[#;][^\r\n]*)?)(\r?\n)?$", re.IGNORECASE)
    sections, includes, matches = [], [], []
    current = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#*#"):
            end = i; break
        h = header.match(line.rstrip("\r\n"))
        if h:
            current = h.group(1).strip()
            sections.append((i, current))
            if current.lower().startswith("include "): includes.append(i)
            if current.startswith("!") and current[1:].strip().lower() == section.lower():
                raise ValueError("Section removal directive; edit manually")
        if current == section:
            m = option.match(line)
            if m: matches.append((i, m))
    # Refuse targets represented in generated settings, even when main config
    # has no local copy. Do not create a competing override.
    current = None
    for line in lines[end:]:
        content = re.sub(r"^\s*#\*#\s?", "", line)
        h = header.match(content.rstrip("\r\n"))
        if h: current = h.group(1).strip()
        if current and current.lower() == section.lower() and option.match(content):
            raise ValueError("Target occurs in SAVE_CONFIG; edit manually")
    headers = [i for i,name in sections if name.lower() == section.lower()]
    if len(headers) > 1 or len(matches) > 1 or (headers and not any(name == section for _,name in sections)):
        raise ValueError("Ambiguous override in [" + section + "]")
    if kind == "bool":
        replacement = "True" if new else "False"
    else:
        replacement = str(int(new)) if kind == "int" else format(float(new), ".12g")
    if matches:
        i, m = matches[0]
        if any(pos > i for pos in includes):
            raise ValueError("Include after override; edit manually")
        value = m.group(2).strip()
        if kind == "bool":
            if value.lower() not in ("true", "false", "1", "0", "yes", "no", "on", "off"):
                raise ValueError("Invalid boolean override")
            parsed = value.lower() in ("true", "1", "yes", "on")
        else:
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                raise ValueError("Invalid numeric override")
            parsed = float(value)
        if parsed != old:
            raise ValueError("Local override differs from active setting: " + key)
        # Continuation lines for a numeric option are not supported.
        if i+1 < end and re.match(r"^\s+[^#;\s\[]", lines[i+1]) and not re.match(r"^\s*[^:=\s]+\s*[:=]", lines[i+1]):
            raise ValueError("Unexpected continuation after setting")
        lines[i] = m.group(1) + replacement + m.group(3) + (m.group(4) or "")
        return "".join(lines).encode("utf-8"), "local"
    if not allow_insert:
        raise ValueError("No explicit override for " + key)
    # Insert only after all includes, in an existing unique local section or
    # a new local section referencing the already-existing effective object.
    nl = "\r\n" if b"\r\n" in raw else "\n"
    if headers:
        start = headers[0]
        if any(pos > start for pos in includes):
            raise ValueError("Include after target section; edit manually")
        insert = next((i for i,_ in sections if i > start), end)
        while insert > start + 1 and not lines[insert-1].strip():
            insert -= 1
        addition = key + ": " + replacement + nl
    else:
        insert = end
        addition = "[" + section + "]" + nl + key + ": " + replacement + nl + nl
    if insert and not lines[insert-1].endswith(("\n", "\r")):
        addition = nl + addition
    lines.insert(insert, addition)
    return "".join(lines).encode("utf-8"), "new"


def _main_config_bytes(printer):
    path = os.path.realpath(printer.get_start_args()['config_file'])
    if os.path.basename(path) != 'printer.cfg':
        raise ValueError('Expected printer.cfg')
    with open(path, 'rb') as f:
        return path, f.read()


def _bowden_review_snapshot(printer, lane):
    hub = lane.hub_obj
    section = hub.fullname
    if section != 'AFC_hub ' + hub.name:
        raise ValueError('Unexpected native hub section')
    path, raw = _main_config_bytes(printer)
    old, unload = hub.afc_bowden_length, hub.afc_unload_bowden_length
    if not all(math.isfinite(v) and v > 0 for v in (old, unload)):
        raise ValueError('Invalid native Bowden lengths')
    # Both native keys are checked and written together; never edit includes.
    for key, value in (('afc_bowden_length', old), ('afc_unload_bowden_length', unload)):
        _panel_settings_replace(raw, section, key, value, value, 'float')
    return dict(path=path, digest=hashlib.sha256(raw).hexdigest(), section=section,
                old=old, unload=unload)


def _bowden_review_bytes(printer, lane, review, proposed):
    if type(proposed) is not int or not 50 <= proposed <= 3000:
        raise ValueError('Invalid calibrated length')
    current = _bowden_review_snapshot(printer, lane)
    if any(current[k] != review[k] for k in current):
        raise ValueError('Configuration or effective length changed; repeat calibration')
    path, raw = _main_config_bytes(printer)
    if path != review['path'] or hashlib.sha256(raw).hexdigest() != review['digest']:
        raise ValueError('printer.cfg changed; repeat calibration')
    updated = raw
    for key, old in (('afc_bowden_length', review['old']), ('afc_unload_bowden_length', review['unload'])):
        if proposed != old:
            updated, _ = _panel_settings_replace(updated, review['section'], key, old, proposed, 'float')
    return path, raw, updated


def _write_reviewed_config(path, raw, updated):
    # All panel config writes share one rolling backup. Publish a complete
    # copy of the reviewed pre-image before replacing the live configuration.
    if raw == updated:
        return None
    path = os.fspath(path)
    backup = path + '.ace-panel.bak'
    parent = os.path.dirname(os.path.abspath(path))

    def compare():
        with open(path, 'rb') as f:
            if f.read() != raw:
                raise ValueError('printer.cfg changed before/during write')

    def sync_parent():
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def stage(data, temps):
        fd, temp = tempfile.mkstemp(prefix='.ace-panel-', dir=parent)
        temps.append(temp)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            shutil.copystat(path, temp)
            os.fsync(f.fileno())
        return temp

    compare()
    if os.path.islink(backup) or (os.path.lexists(backup) and not os.path.isfile(backup)):
        raise ValueError('Expected regular ACE config backup')
    temps = []
    try:
        config_temp = stage(updated, temps)
        backup_temp = stage(raw, temps)
        compare()
        os.replace(backup_temp, backup)
        sync_parent()
        compare()
        os.replace(config_temp, path)
        sync_parent()
    finally:
        for temp in temps:
            if os.path.exists(temp):
                os.unlink(temp)
    return os.path.basename(backup)


def _eject_check_firmware_error(unit, slot, status, move_start):
    """Use native firmware error decoding, including the latest heartbeat."""
    frames = [status]
    if move_start is not None and (getattr(unit, '_hw_status_time', 0) or 0) > move_start:
        frames.append(getattr(unit, '_cached_hw_status', None))
    for frame in frames:
        if unit._slot_in_error(frame, slot):
            unit._note_move_error(frame, slot)
            raise ValueError('ACE2 firmware reported eject movement error')
    if move_start is not None and getattr(unit, '_last_move_error', None):
        raise ValueError('ACE2 firmware reported eject movement error')


def _eject_sensor_read(unit, ace, guard):
    from extras.AFC_ACE2 import ACETimeoutError
    reactor = unit.afc.reactor
    for attempt, timeout in enumerate(_CC1_ACK_TIMEOUTS):
        guard()
        try:
            result = ace.send_command('get_sensor_state', timeout=timeout)
        except ACETimeoutError:
            guard()
            if attempt == len(_CC1_ACK_TIMEOUTS)-1:
                raise
            reactor.pause(reactor.monotonic() + .5)
        else:
            guard()
            return result


def eject_release_sample(unit, lane, ace, serial, loaded=None, *, allow_stopping=False,
                         move_start=None):
    """Stopped eject only: use native CMD6/73, require independently corroborated sensor release."""
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    if not unit._operation_active or lane.name == loaded:
        raise ValueError('eject release requires owned operation and unloaded target')
    slot = unit._get_slot(lane.name)
    guard = lambda: _eject_check_path(unit, ace, serial, loaded, lane=lane)
    mask = _eject_sensor_read(unit, ace, guard).get(SENSOR_MASK_KEY)
    if type(mask) is not int or not 0 <= mask < (1 << 17):
        raise ValueError('unverified CMD73 sensor mask')
    status = _status_read(unit, ace, guard)
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    if not unit._operation_active:
        raise ValueError('eject operation ended')
    _eject_check_firmware_error(unit, slot, status, move_start)
    slots = status.get('slots', [])
    other = unit._get_slot(loaded) if loaded is not None else None
    if not _stationary_target(status, slot, other):
        # Preserve the legacy optional moving observation. Never treat it as
        # completion; normal eject only uses stationary samples.
        if (allow_stopping and status.get(EJECT_LIVE_KEY) is True and len(slots) == 4
                and slots[slot].get('slot_status') == 'rollback'):
            return 'moving'
        raise ValueError('eject motor or slot state not confirmed idle')
    if other is not None:
        if not mask & (1 << (4 * other)) or slots[other]['status'] != 'ready':
            raise ValueError('loaded slot no longer present')
    present = bool(mask & (1 << (4 * slot)))
    empty = slots[slot]['status'] == 'empty'
    return 'clear' if not present and empty else 'occupied' if present and not empty else 'inconsistent'


def verify_eject_release(unit, lane, ace, serial, loaded=None):
    """Two consecutive complete clear samples within reference 2 s window.

    No motion, state writes or command registration. Caller must confirm STOP
    and maintain exclusive ownership.
    """
    reactor = unit.afc.reactor
    deadline = reactor.monotonic() + 2.
    hard_deadline=deadline+60.
    clear = 0
    while reactor.monotonic() < deadline:
        began=reactor.monotonic()
        sample = eject_release_sample(unit, lane, ace, serial, loaded)
        elapsed=reactor.monotonic()-began
        # Only delayed successful reads extend the local observation window.
        if elapsed>=2.:
            deadline=min(hard_deadline,deadline+elapsed)
        if reactor.monotonic() >= deadline:
            break
        clear = clear + 1 if sample == 'clear' else 0
        if clear == 2:
            return True
        reactor.pause(min(deadline, reactor.monotonic() + .1))
    raise ValueError('eject sensor release not confirmed')


def eject_plan(lane, unit):
    """Use native geometry and one configured speed, no park reference.

    Set native eject_buffer: 500 in the user's own CFG to retain the previous
    hybrid budget. Keep the existing 75 mm/s ceiling and 10 mm stop reserve.
    """
    dist, speed = lane.dist_hub, unit.retract_speed
    if not (math.isfinite(dist) and 1 <= dist <= 10000 and
            math.isfinite(speed) and speed >= 1) or lane.tool_loaded:
        raise ValueError('invalid eject geometry, speed or loaded target')
    native_length = unit._get_eject_length(lane)
    if _cc1_runout_unload(unit, lane) and not lane.loaded_to_hub:
        # No proven park reference. Cover the full native loaded path plus
        # the configured eject buffer, rather than the staged/initial length.
        native_length = unit._get_unload_length(lane) + unit.eject_buffer
    elif getattr(unit, "_cc1_initial_bound", False) and not lane.loaded_to_hub and lane.raw_load_state:
        dist = initial_length(unit, lane)
        native_length = dist + unit.eject_buffer
    if (not math.isfinite(native_length) or not dist <= native_length <= 10500
            or int(native_length) <= 10):
        raise ValueError('invalid native eject length')
    budget = int(native_length)
    speed = int(min(speed, 75))
    return {'expected': int(dist), 'budget': budget,
            'length': budget - 10, 'speed': speed,
            'timeout': budget / speed + 30}


def eject_transport_preview(unit, lane, length, speed, deadline, *, loaded=None):
    """Original AFC movement waiter; CC1 release confirmation only at rest.

    The native waiter tolerates missing CMD6 replies within its bounded
    window. No CMD73 or CMD76 during movement, no repeated motor command.
    """
    ace = unit._ace
    serial = ace._serial if ace else None
    reactor = unit.afc.reactor
    now = reactor.monotonic
    slot = unit._get_slot(lane.name)
    if (type(length) is not int or not 1 <= length <= 10500
            or not 0 < speed <= 75 or not math.isfinite(deadline)):
        raise ValueError('invalid eject transport')

    def connected():
        if not _encoder_connection(unit, ace, serial):
            raise ValueError('eject STOP unconfirmed after connection change')

    def guard():
        connected()
        _eject_check_path(unit, ace, serial, loaded, lane=lane)
        if not unit._operation_active or lane.name == loaded:
            raise ValueError('eject operation ended or target loaded')

    before = eject_release_sample(unit, lane, ace, serial, loaded)
    # During rollover the tail may still be between the insert sensor and
    # drive gears. Do the native eject even if the insert sensor reads empty.
    # The preceding adaptive unload has already verified the physical path
    # and encoder motion. Keep the final stopped CMD6/73 checks unchanged.
    if before != 'occupied' and not (before == 'clear' and loaded is None
            and _cc1_runout_unload(unit, lane)):
        raise ValueError('eject requires occupied target before motion')
    if now() >= deadline:
        raise ValueError('eject time budget exhausted')
    unit._last_move_error = None
    sent = now()
    from extras.AFC_ACE2 import ACETimeoutError
    error = None
    waiter_failed = False
    try:
        # Same command as native AFC; no artificial 0.5 s ACK ceiling.
        ace.unwind_filament(slot, length, speed)
        guard()
        def path_guard():
            # Native waiter checks this between polls. Always false: this is
            # not a forward-feed sensor and must never invoke stop_feed.
            guard()
            if now() >= deadline:
                raise ValueError('eject motion timeout')
            _eject_check_firmware_error(unit, slot, None, sent)
            return False
        if not unit._wait_for_feed_complete(slot, length, speed,
                SimpleNamespace(get_toolhead_pre_sensor_state=path_guard)):
            waiter_failed = True
            raise ValueError('native eject movement not confirmed')
        guard()
        _eject_check_firmware_error(unit, slot, None, sent)
    except Exception as exc:
        error = exc
    # Always send STOP once, even after a lost motion ACK. Do not send it
    # to a different connection. Confirm independently of the failed path.
    connected()
    ace.stop_unwind_filament(slot)
    until = now() + 10.
    count = 0
    while now() < until:
        connected()
        try:
            status = _status_read(unit, ace, connected)
        except ACETimeoutError:
            break
        count = count + 1 if _stationary_target(status, slot, unit._get_slot(loaded) if loaded is not None else None) else 0
        if count >= 2:
            break
        reactor.pause(now() + .5)
    if count < 2:
        _cc1_stop_verified(unit,ace,slot,'stop_unwind_filament',connected,
            lambda: _cc1_stationary_read(unit,ace,slot,connected,
                other=unit._get_slot(loaded) if loaded is not None else None, allow_empty=True))
    recoverable = isinstance(error,ACETimeoutError) or waiter_failed
    if error is not None and not recoverable:
        raise error
    # At rest only: confirm sensor state (including other loaded lane) before
    # success or the manual-removal prompt. A timeout is not a clear sensor.
    until = now() + 10.
    hard_until=until+60.
    last = None
    count = 0
    while now() < until:
        started_read=now()
        outcome = eject_release_sample(unit, lane, ace, serial, loaded, move_start=sent)
        # Read retry time must not consume the local sensor settling window.
        until = min(hard_until,until+max(0.,now()-started_read-4.))
        count = count + 1 if outcome == last and outcome in ('clear','occupied') else 1
        last = outcome
        if count >= 2 and outcome in ('clear','occupied'):
            if error is not None:
                if before != 'occupied' or outcome != 'clear':
                    raise error
                unit.logger.debug('CC1 communication: eject release confirmed after missing reply', only_debug=True)
            return outcome, sent
        reactor.pause(now()+.5)
    raise ValueError('eject stopped sensor state unconfirmed')


def _show_eject_prompt(unit, gcmd, prompt):
    """Use native AFC prompt helper and the exact 2.8.27 panel vocabulary."""
    from extras.AFC_respond import AFCprompt
    lane, state = prompt['lane'], prompt['state']
    title = 'Remove filament'
    footer = None
    if state == 'waiting':
        text = (f'{lane}: Motor stopped. Remove the filament at the ACE inlet only if it slides out freely. Do not force it.\n'
                'Wait up to 120 seconds. OK appears after verified sensor release. Do not insert new filament.')
    elif state == 'verified':
        text = (f'{lane}: Filament removed, sensor release confirmed.\n'
                'OK closes this notice.')
    elif state == 'failed':
        title = 'Eject not confirmed'
        text = (f'{lane}: Removal not safely verified. Do not pull further. Inspect the filament path and console.\n'
                'OK does not reset the error.')
    else:
        raise ValueError('unknown eject prompt state')
    if state != 'waiting':
        footer = [('OK', f"AFC_ACE_EJECT_ACK UNIT={unit.name} ID={prompt['id']}", 'primary')]
    AFCprompt(gcmd, unit.logger).create_custom_p(title, text, footer_buttons=footer)


def _wait_manual_eject(unit, lane, ace, serial, loaded, gcmd, move_start):
    """Stationary removal only. No motor command or encoder prerequisite."""
    reactor = unit.afc.reactor
    deadline = reactor.monotonic() + 120.
    clear = 0
    prompt = None
    try:
        while reactor.monotonic() < deadline:
            sample = eject_release_sample(unit, lane, ace, serial, loaded, move_start=move_start)
            if reactor.monotonic() >= deadline:
                break
            clear = clear + 1 if sample == 'clear' else 0
            if clear >= 2:
                if prompt:
                    prompt['state'] = 'verified'
                    _show_eject_prompt(unit, gcmd, prompt)
                return
            if sample == 'occupied' and prompt is None:
                prompt = {'id': uuid.uuid4().hex, 'lane': lane.name, 'state': 'waiting'}
                unit._cc1_eject_prompt = prompt
                _show_eject_prompt(unit, gcmd, prompt)
            reactor.pause(min(deadline, reactor.monotonic() + .5))
        raise ValueError('manual removal not confirmed within 120 s; inspect path')
    except Exception:
        if prompt:
            prompt['state'] = 'failed'
            _show_eject_prompt(unit, gcmd, prompt)
        raise


def eject_single_preview(unit, lane, gcmd):
    """One-speed eject inside the native operation; no separate park evidence."""
    afc = unit.afc
    loaded = afc.current
    ace = unit._ace
    rollover = loaded is None and _cc1_runout_unload(unit, lane)
    if (unit.type != 'ACE2' or lane.name not in unit.lanes
            or unit.lanes[lane.name] is not lane or lane.tool_loaded or lane.name == loaded
            or set(unit.lanes) != set(afc.lanes) or len(afc.tools) != 1
            or any(afc.lanes[n] is not l for n, l in unit.lanes.items())
            or (loaded is not None and loaded not in unit.lanes)
            or unit.printer.is_shutdown() or (afc.function.is_printing() and not rollover)
            or (afc.error_state and not afc.function.is_paused())
            or (afc.in_toolchange and not rollover)
            or afc.get_bypass_state() or not ace or not ace.connected or ace._serial is None):
        raise ValueError('eject requires single ACE2, single toolhead, nonprinting state and unloaded target')
    serial = ace._serial
    plan = eject_plan(lane, unit)
    if not unit._operation_active:
        raise ValueError('eject requires native operation')
    slot = unit._get_slot(lane.name)
    # The original LANE_UNLOAD calls lane_unloading/prepare_unload, which can
    # start rollback assist. End it through the same native method as eject.
    afc.toolhead.wait_moves()
    if unit._ace is not ace or not ace.connected or ace._serial is not serial:
        raise ValueError('ACE2 connection changed before eject')
    unit._stop_feed_assist(slot)
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    if not unit._wait_for_ace_ready():
        raise ValueError('ACE2 not ready for eject')
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    # Supersede an earlier terminal notice (a stale acknowledgement cannot
    # close the new one). Never register or wait on a G-code during the move.
    if getattr(unit, '_cc1_eject_prompt', None):
        from extras.AFC_respond import AFCprompt
        unit._cc1_eject_prompt = None
        AFCprompt(gcmd, unit.logger).p_end()
    outcome, move_start = eject_transport_preview(
        unit, lane, plan['length'], plan['speed'],
        afc.reactor.monotonic() + plan['timeout'], loaded=loaded)
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    unit.logger.info(f'CC_ACE eject {lane.name}: verified stopped, sensor={outcome}; '
                     f'native rollback length={plan["length"]} mm')
    if outcome == 'occupied':
        _wait_manual_eject(unit, lane, ace, serial, loaded, gcmd, move_start)
    _eject_check_path(unit, ace, serial, loaded, lane=lane)
    return True


def bind_eject_preview(unit):
    """Native public eject hook; allow paused spare slots, never an active tool lane."""
    if unit.type != 'ACE2' or getattr(unit, '_cc1_eject_preview_bound', False):
        raise ValueError('CC1 eject preview requires unmodified ACE2 unit binding')
    install_decoder(unit)

    def eject(self, lane, gcmd):
        ace = self._ace
        serial = ace._serial if ace else None
        try:
            with self._operation():
                eject_single_preview(self, lane, gcmd)
                # Same three success updates as original _eject_lane_inner;
                # native AFC.LANE_UNLOAD retains its outer spool/LED/save flow.
                lane.loaded_to_hub = False
                self._set_hub_state(lane, False)
                self._hub_load_suppressed.add(lane.name)
                deferred = getattr(self, '_cc1_deferred_eject', None)
                if deferred is not None:
                    deferred.discard(lane.name)
        except Exception as exc:
            # Native lane_unloading may already have armed rollback assist
            # before a preflight refusal. End only that target's native assist
            # on the same connection; do not address a replacement device.
            if (ace and serial and self._ace is ace and ace.connected and ace._serial is serial
                    and self.lanes.get(lane.name) is lane and not lane.tool_loaded
                    and lane.name != self.afc.current):
                slot = self._get_slot(lane.name)
                if slot in self._rollback_assist_active:
                    self._stop_feed_assist(slot)
            self.afc.error.handle_lane_failure(lane, 'CC1 eject: ' + str(exc),
                                               pause=False, gcmd=gcmd)
            # Original AFC.LANE_UNLOAD ignores return values. An exception
            # is required to prevent false success and clearing the spool.
            raise gcmd.error('CC1 eject failed: ' + str(exc)) from exc
        finally:
            # Native _eject_lane_checked also clears prepare_unload's guard.
            self._operation_active = False
            self._prev_states_stale = True

    unit.eject_lane = MethodType(eject, unit)
    unit._cc1_eject_preview_bound = True


_CANVAS_RESTORE_SOURCE_SHA256 = "a624476699620d2ee20d395569d3b8ebfce7613eda7a0765df647cde03322732"
_CANVAS_CLEAR_Y = 250.0
_CANVAS_REAR_SPEED = 20.0  # F1200, the COSMOS/R1 tray approach


def _canvas_tray_target(pos):
    return 201.5 <= pos[0] <= 202.5 and 263.5 <= pos[1] <= 265.0


def _canvas_restore_preflight(afc):
    """Reject uncertain XY coordinates before any new restore motion."""
    if not afc.function.is_homed(for_move=True):
        raise afc.printer.command_error("CANVAS tray restore requires homed XYZ")
    saved = afc.last_gcode_position
    physical_saved = afc.last_toolhead_position
    current = afc.gcode_move.last_position
    physical_current = afc.toolhead.get_position()
    for logical, physical in ((saved, physical_saved), (current, physical_current)):
        if any(not math.isfinite(v) for v in (*logical[:2], *physical[:2])):
            raise afc.printer.command_error("CANVAS tray restore: invalid XY coordinates")
        if any(abs(logical[i] - physical[i]) > 0.05 for i in (0, 1)):
            raise afc.printer.command_error(
                "CANVAS tray restore: XY transform mismatch; inspect position manually")
    if not (_canvas_tray_target(saved) and _canvas_tray_target(physical_saved)):
        raise afc.printer.command_error("CANVAS tray restore: saved target inconsistent")
    speed = afc._get_resume_speed()
    if not math.isfinite(speed) or speed <= 0.0:
        raise afc.printer.command_error("CANVAS tray restore: invalid resume speed")


def _canvas_restore_xy(afc, newpos):
    """At the native restore Z, travel via the R1 corridor; never move E."""
    tx, ty = afc.last_gcode_position[:2]
    speed = afc._get_resume_speed()
    afc.logger.info(
        f"AFC_ACE: CANVAS tray restore from X{newpos[0]:.3f} Y{newpos[1]:.3f} "
        f"to X{tx:.3f} Y{ty:.3f} via Y250; rear approach <=20 mm/s")
    if abs(newpos[0] - tx) > 1e-6:
        if abs(newpos[1] - _CANVAS_CLEAR_Y) > 1e-6:
            # Slow down when leaving the rear area; front approach uses resume speed.
            leave_speed = min(speed, _CANVAS_REAR_SPEED) if newpos[1] > _CANVAS_CLEAR_Y else speed
            newpos[1] = _CANVAS_CLEAR_Y
            afc.gcode_move.move_with_transform(newpos, leave_speed)
            afc.toolhead.wait_moves()
        newpos[0] = tx
        afc.gcode_move.move_with_transform(newpos, speed)
        afc.toolhead.wait_moves()
    # X is now aligned with the saved tray target. Keep the saved Y (264 or 265).
    newpos[:2] = afc.last_gcode_position[:2]
    afc.gcode_move.move_with_transform(newpos, min(speed, _CANVAS_REAR_SPEED))
    afc.toolhead.wait_moves()



def bind_restore_preview(afc, raw_config):
    """Explicit offline binding; preserve native restore and intercept its first XY move."""
    original = afc.restore_pos
    if getattr(original, "_cc1_restore", False):
        return original
    native = getattr(original, "__func__", None)
    if native is None or hashlib.sha256(textwrap.dedent(inspect.getsource(native)).strip().encode()).hexdigest() != _CANVAS_RESTORE_SOURCE_SHA256:
        raise ValueError("unsupported native restore_pos source")
    # Raw config is include-expanded before the unit adds defaults.
    # Require the known CC1/R1 tray geometry rather than guessing on other machines.
    try:
        x_max = float(raw_config["stepper_x"]["position_max"])
        y_max = float(raw_config["stepper_y"]["position_max"])
        kick_x = float(raw_config["gcode_macro kick"]["variable_end_kick_x"])
        tray = raw_config["gcode_macro move_to_tray"]["gcode"]
        clean = raw_config["gcode_macro clean_nozzle"]["gcode"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("CANVAS tray restore: CC1/R1 geometry not found") from exc
    def motion_lines(gcode):
        return [" ".join(line.split(";", 1)[0].upper().split())
                for line in gcode.splitlines() if line.strip().upper().startswith(("G0 ", "G1 "))]
    tray_moves = motion_lines(tray)
    clean_moves = motion_lines(clean)
    expected_tray = ["G0 Y250 F12000", "G0 X202 F12000", "G0 Y264 F1200"]
    expected_clean = ["G1 X165", "G1 Y250 F6000", "G1 X190 F8000", "G1 Y264.5 F1200"]
    if ((x_max, y_max, kick_x) != (256.0, 265.0, 181.0)
            or tray_moves != expected_tray
            or not any(clean_moves[i:i+len(expected_clean)] == expected_clean
                       for i in range(len(clean_moves)))):
        raise ValueError("CANVAS tray restore requires CC1 CANVAS motion revision R1")

    @wraps(original)
    def guarded_restore(move_z_first=True):
        if not afc.position_saved or not (_canvas_tray_target(afc.last_gcode_position) or _canvas_tray_target(afc.last_toolhead_position)):
            return original(move_z_first)
        _canvas_restore_preflight(afc)
        gm = afc.gcode_move
        move = gm.move_with_transform
        # Native restore mutates last_position before calling its transform.
        # Preserve starting XY for the corridor; retain native Z and E.
        xy = list(gm.last_position[:2])
        had = 'move_with_transform' in vars(gm)
        previous = vars(gm).get('move_with_transform')
        first = True
        skip_z = bool(move_z_first)
        def routed(pos, speed):
            nonlocal first, skip_z
            if skip_z:
                skip_z = False
                return move(pos, speed)
            if not first:
                return move(pos, speed)
            first = False
            # Restore the original method before executing intermediate moves.
            if had:
                gm.move_with_transform = previous
            else:
                del gm.move_with_transform
            pos[:2] = xy
            return _canvas_restore_xy(afc, pos)
        gm.move_with_transform = routed
        try:
            return original(move_z_first)
        finally:
            if first:
                if had:
                    gm.move_with_transform = previous
                else:
                    del gm.move_with_transform
    guarded_restore._cc1_restore = True
    afc.restore_pos = guarded_restore
    return guarded_restore

def initial_limit(distances, park, *, reserve=0):
    """Insertion target: configured grip-to-hub distance minus park and reserve.

    Use the shortest lane for the shared setting; the actual move uses its own
    lane limit. These are configured distances, not an absolute position sensor.
    """
    distances = tuple(distances)
    if (type(park) not in (int, float) or not math.isfinite(park) or not 1 <= park
            or not distances or any(type(d) not in (int, float) or not math.isfinite(d)
                                    or not INITIAL_MIN_DISTANCE + park + reserve <= d <= 10000
                                    for d in distances)):
        raise ValueError('invalid initial feed hub/park geometry')
    return math.floor(min(distances) - park - reserve)


def initial_length(unit, lane):
    n = unit.stage_initial_dist
    park = lane.hub_obj.hub_clear_move_dis
    if getattr(unit, '_cc1_auto_initial_distance', False):
        return initial_limit((lane.dist_hub,), park, reserve=INITIAL_PARK_RESERVE)
    maximum = initial_limit((lane.dist_hub,), park)
    if (type(n) not in (int,float) or not math.isfinite(n) or int(n) != n
            or not INITIAL_MIN_DISTANCE <= n <= maximum):
        raise ValueError('initial feed requires %d–%d mm, leaving %g mm before hub (park distance)'
                         % (INITIAL_MIN_DISTANCE, maximum, park))
    return int(n)


def _rfid_result_code(data):
    # Native dump_fields uses a scalar for a single field; omitted proto3
    # zero is legal. Reject ambiguous/repeated/malformed result codes.
    raw = data.get('raw') if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return None
    if 12 in raw and '12' in raw:
        return None
    code = raw.get(12, raw.get('12', 0))
    return code if type(code) is int and code >= 0 else None


def _valid_initial_rfid(data, slot):
    if (not isinstance(data, dict) or type(data.get('index')) is not int
            or data['index'] != slot or data.get('rfid') != 2
            or _rfid_result_code(data) != 0
            or not isinstance(data.get('type'), str)
            or not re.fullmatch(r'[A-Za-z0-9 +_./-]{1,32}', data['type'])):
        return None
    return data


def initial_rfid(ace, slot):
    """One optional live-read; never enable factory identify or move to find a tag."""
    try:
        data = ace.send_command('filament_identify', {'index': slot}, timeout=2.)
    except Exception:
        return None
    return _valid_initial_rfid(data, slot)


def _rfid_job_active(unit):
    fn = getattr(unit.afc, 'function', None)
    try:
        # Native is_printing() checks print_stats == 'printing' only.
        # in_print() also includes paused jobs; a pause must permit RFID.
        return fn.is_printing()
    except Exception:
        # If job state is unavailable, skip optional RFID, never fail loading.
        return True


def _rfid_compare_rgb(value):
    """Compare panel and tag RGB; ACE RFID writes nominal black as 01 01 01."""
    if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value):
        value = tuple(int(value[i:i+2],16) for i in (1,3,5))
    if (not isinstance(value, (tuple,list)) or len(value) != 3
            or any(type(v) is not int or not 0 <= v <= 255 for v in value)):
        return None
    rgb = tuple(value)
    return (0,0,0) if rgb == (1,1,1) else rgb


def _rfid_tag_key(data):
    sku = data.get('sku')
    sku = sku.upper() if isinstance(sku,str) and re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',sku) else ''
    return (sku, data['type'].casefold(),
            _rfid_compare_rgb(data.get('color')) if data.get('colors_rgba') else None)


def _rfid_neighbor_reference(unit, slot, occupied):
    """Read existing AFC metadata only; no IO, new status poll or persisted ID.

    The panel's product identity and RGB are our reference. When only a
    material and color exist, use them conservatively. A valid sensor state
    proves filament presence, not the physical presence or identity of a tag.
    """
    if occupied is False:
        return ('empty',)
    if occupied is not True:
        return ('unknown',)
    try:
        sibling = unit._reader_sibling_slot(slot)
        lanes = [l for n,l in unit.lanes.items() if unit._get_slot(n) == sibling]
        if len(lanes) != 1:
            return ('unknown',)
        lane = lanes[0]
        vendor = getattr(lane,'spool_vendor','')
        name = getattr(lane,'filament_name','')
        material = getattr(lane,'material','')
        if not isinstance(material,str) or not material.strip():
            material = name
        rgb = _rfid_compare_rgb(getattr(lane,'color',None))
        if (not isinstance(material,str) or not material.strip() or rgb is None):
            return ('unknown',)
        return ('occupied', _rfid_catalog_sku(vendor,name) or '',
                material.strip().casefold(), rgb)
    except Exception:
        return ('unknown',)


_RFID_BASE_TYPES = frozenset(('pla','pla+','pla-cf','petg','petg-cf','abs','asa',
                              'pc','pa','pa-cf','paht-cf','tpu','hips','pva','pp',
                              'peba','pet','pet-cf','pbt'))


def _rfid_neighbor_relation(reference, data):
    """Return distinct, neighbor or unknown; never infer a UID from a SKU."""
    if reference == ('empty',):
        return 'distinct'
    if not reference or reference[0] != 'occupied':
        return 'unknown'
    _, nsku, nmaterial, nrgb = reference
    sku, material, rgb = _rfid_tag_key(data)
    if rgb is None:
        return 'unknown'
    # Different known colors, including black normalization, suffice for
    # product metadata comparison even when an original SKU is not in catalog.
    if rgb != nrgb:
        return 'distinct'
    if nsku and sku == nsku:
        return 'neighbor'
    if nsku and sku:
        # Distinguish two demonstrably different catalog products of the
        # same color; do not treat an unknown/alternative SKU as proof.
        profile = _rfid_catalog_profile(data)
        if profile and _rfid_catalog_sku(profile[0],profile[1]) == sku:
            return 'distinct'
    if material == nmaterial or (' '+material+' ') in (' '+nmaterial+' '):
        return 'neighbor'
    if material in _RFID_BASE_TYPES and nmaterial in _RFID_BASE_TYPES:
        return 'distinct'
    return 'unknown'


def _rfid_select_candidate(reference, candidates):
    """Select exactly one distinct product/color, not a majority or first read."""
    distinct, unknown, neighbors = [], 0, 0
    for data in candidates:
        relation = _rfid_neighbor_relation(reference, data)
        if relation == 'distinct':
            distinct.append(data)
        elif relation == 'neighbor':
            neighbors += 1
        else:
            unknown += 1
    if len(distinct) == 1 and not unknown:
        return distinct[0], 'unique candidate; neighbor profiles filtered=%d' % neighbors
    if not distinct and neighbors and not unknown:
        return None, 'only matching neighbor tag data; manual settings enabled'
    if not distinct and not unknown:
        return None, 'no valid tag'
    return None, ('ambiguous RFID data; distinct=%d neighbor=%d unknown=%d; manual settings enabled'
                  % (len(distinct),neighbors,unknown))


class _InitialRFIDScan:
    """Optional, insertion-scoped live reads alongside the native motion waiter.

    Use existing CMD6 replies and the waiter's local sensor callback; no new
    timers, no status polls, no motor commands and no synchronous wait in motion.
    Only one current CMD68 attempt. Native dispatch still owns all request IDs
    and health supervision; an unanswered optional read expires locally and
    the next tick may retry with fresh motion evidence.
    """
    INTERVAL = .35
    FAST_INTERVAL = .10
    FAST_WINDOW = 1.
    REPLY_TIMEOUT = 2.
    STATUS_AGE = .8
    NUDGE_MIN_REPLIES = 2
    NO_TAG_REPLIES = 3

    def __init__(self, unit, lane, ace, serial, slot):
        self.unit, self.lane, self.ace, self.serial, self.slot = unit, lane, ace, serial, slot
        self.now = unit.afc.reactor.monotonic
        self.active = False
        self.floor = None
        self.ordinal = -1
        self.motion_stamp = None
        self.pending = None
        self.last_sent = -float('inf')
        self.fast_until = -float('inf')
        self.last_sent_fast = False
        self.fast_windows = self.fast_attempts = 0
        self.collision_seen = False
        # Classify the existing one-second fast window. No extra reads,
        # timer, or motion is needed to decide whether it warrants a shift.
        self.fast_epoch = None
        self.fast_code4 = self.fast_matches = self.fast_no_tags = 0
        self.fast_had_reply = False
        self.fast_bad = True
        self.pending_move_epoch = None
        self.neighbor_nudge = 'not requested'
        self.discarded_for_nudge = 0
        self.move_epoch = 0
        self.no_tag_run = 0
        self.appeared = set()
        self.shifted = False
        self.restored = False
        self.attempts = self.replies = self.timeouts = 0
        self.codes = {}
        # Up to 32 distinct validated product/color records; repeated reads
        # only increment counts. No extra reads outside the existing waiter.
        self.candidates = {}
        self.candidate_counts = {}
        self.neighbor = None
        self.neighbor_occupied = None
        self.neighbor_changed = False
        self.data = None
        self.reason = ''
        self.blocked = False
        self.stopped = False
        self.fallback = False

    def __enter__(self):
        self.original = self.ace._handle_response
        self.had_handler = '_handle_response' in vars(self.ace)
        self.old_handler = vars(self.ace).get('_handle_response')
        def handler(response):
            try:
                self.observe(response)
            except Exception as exc:
                # RFID must never interrupt native serial response handling.
                self.stopped = True
                self.reason = 'optional observation failed: ' + str(exc)
            return self.original(response)
        self.ace._handle_response = handler
        return self

    def __exit__(self, *exc):
        if self.had_handler:
            self.ace._handle_response = self.old_handler
        else:
            del self.ace._handle_response

    def same_connection(self):
        return _encoder_connection(self.unit, self.ace, self.serial)

    def note_status(self, status):
        # Occupancy and an armed Feed Assist are not a print job. The
        # shared antenna can still report collisions; do not preclude reads.
        rows = status.get('slots') if isinstance(status, dict) else None
        if (not isinstance(rows, list) or len(rows) != 4
                or any(not isinstance(r, dict) or r.get('index') != i
                       or r.get('status') not in ('ready', 'empty')
                       for i, r in enumerate(rows))):
            return None
        try:
            sibling = self.unit._reader_sibling_slot(self.slot)
            occupied = (rows[sibling]['status'] == 'ready' if type(sibling) is int
                        and 0 <= sibling < len(rows) and sibling != self.slot else None)
        except Exception:
            occupied = None
        reference = _rfid_neighbor_reference(self.unit,self.slot,occupied)
        if self.neighbor is None:
            self.neighbor = reference
            self.neighbor_occupied = occupied
        elif reference != self.neighbor or occupied != self.neighbor_occupied:
            self.neighbor_changed = True
        return rows

    def collect(self, data):
        if data is None:
            return
        key = _rfid_tag_key(data)
        if key not in self.candidates:
            if len(self.candidates) >= 32:
                self.stopped = True
                self.reason = 'too many distinct RFID candidates'
                return
            self.candidates[key] = data
            self.candidate_counts[key] = 0
        self.candidate_counts[key] += 1

    def _matches_neighbor(self, data):
        ref = self.neighbor
        if data is None or not ref or ref[0] != 'occupied':
            return False
        key = _rfid_tag_key(data)
        _, sku, material, rgb = ref
        return (key[2] is not None and key[2] == rgb
                and (not sku or key[0] == sku)
                and (key[1] == material or (' '+key[1]+' ') in (' '+material+' ')))

    def _note_scan_reply(self, code, raw, valid, moving):
        # A tag appearing after a short genuine no-tag run while the target
        # rotates can be its tag even if its product matches the neighbor.
        # This is deliberately a simple inference, not a physical UID proof.
        empty = (moving and code == 3 and raw.get('rfid') == 0
                 and not (raw.get('sku') or raw.get('type') or raw.get('colors_rgba')))
        if empty:
            self.no_tag_run += 1
        else:
            if moving and valid is not None and self.no_tag_run >= self.NO_TAG_REPLIES:
                self.appeared.add(_rfid_tag_key(valid))
            self.no_tag_run = 0

        # A single no-tag reply rules out the code-4-only path, but is not
        # yet a sustained no-tag phase. Retain the window for corroboration
        # by repeated known neighbor hits, including immediately afterwards.
        # A real no-tag run, other error, stale response or timeout cancels
        # both paths. No extra window or delayed motion is introduced.
        if self.fast_epoch != self.move_epoch:
            return
        matches = self._matches_neighbor(valid)
        if moving and self.last_sent_fast:
            self.fast_had_reply = True
        if not moving:
            self.fast_bad = True
        elif empty:
            self.fast_no_tags += 1
            if self.no_tag_run >= self.NO_TAG_REPLIES:
                self.fast_bad = True
        elif self.last_sent_fast:
            if code == 4:
                self.fast_code4 += 1
            elif matches:
                self.fast_matches += 1
            else:
                self.fast_bad = True
        elif code != 4 and not matches:
            self.fast_bad = True
        elif matches and self.fast_code4+self.fast_matches+self.fast_no_tags > 0:
            self.fast_matches += 1

    def nudge_ready(self):
        if (self.blocked or self.stopped or not self.same_connection()
                or self.neighbor_changed or self.neighbor_occupied is not True
                or self.shifted or self.fast_epoch != self.move_epoch
                or self.fast_bad or not self.fast_had_reply or self.now() < self.fast_until
                or self.pending is not None or self.appeared
                or len(self.candidates) > 1):
            return False
        if self.candidates and not self._matches_neighbor(next(iter(self.candidates.values()))):
            return False
        # Repeated actual code 4 in the fast window, or repeated neighbor
        # matches corroborating an actual fast reply. Not elapsed time alone.
        return (self.fast_matches >= self.NUDGE_MIN_REPLIES
                or (self.fast_matches == 0 and self.fast_no_tags == 0
                    and self.fast_code4 >= self.NUDGE_MIN_REPLIES))

    def start_shift(self):
        # Pre-shift matching hits must not be used as evidence that the
        # moving target was read after changing the antenna situation.
        self.shifted = True
        self.no_tag_run = 0
        self.appeared.clear()
        self.fast_bad = True

    def choose(self):
        # Also called after the existing final stationary checks: a still
        # pending timely response may have arrived without any extra wait.
        self.data = None
        if self.blocked or self.stopped or not self.same_connection():
            return None
        if self.neighbor_changed:
            self.reason = 'neighbor occupancy or metadata changed; manual settings enabled'
            return None
        try:
            self.data, self.reason = _rfid_select_candidate(self.neighbor, self.candidates.values())
            # Keep full-scan, distinct-profile selection. A single valid
            # candidate observed after a real no-tag run may also be used
            # with identical/unknown neighbor metadata. No extra passages,
            # shift or UID are required; never resolve multiple candidates
            # with this heuristic.
            if (self.data is None and len(self.candidates) == 1
                    and self.neighbor_occupied is not None):
                key, candidate = next(iter(self.candidates.items()))
                if (key in self.appeared
                        and (_rfid_neighbor_relation(self.neighbor,candidate) != 'neighbor'
                             or self._matches_neighbor(candidate))):
                    self.data = candidate
                    self.reason = 'single tag appeared after confirmed no-tag replies during feed'
            if self.shifted and not self.restored:
                self.data = None
                self.reason = 'awaiting verified neighbor park restoration'
        except Exception as exc:
            self.stopped = True
            self.reason = 'optional RFID selection failed: ' + str(exc)
        return self.data

    def begin_move(self, status, retract=False):
        self.move_epoch += 1
        self.no_tag_run = 0
        self.fast_bad = True
        self.note_status(status)
        self.floor = self.ace._next_request_id
        self.ordinal = -1
        self.motion_stamp = None
        self.active = not retract

    def end_move(self):
        self.active = False
        self.motion_stamp = None
        self.no_tag_run = 0
        if self.now() < self.fast_until:
            self.fast_bad = True

    def observe(self, response):
        if not self.same_connection() or not isinstance(response, dict):
            return
        rid = response.get('id')
        if type(rid) is not int or not 0 <= rid <= 0xffff:
            return
        cmd = response.get('_cmd')
        if cmd == 68 and self.pending is not None and rid == self.pending[0]:
            # Native async IDs are still present before original dispatch.
            if rid not in self.ace._async_ids or rid in self.ace._pending:
                return
            self.expire()
            if self.pending is None:
                return
            request_epoch = self.pending_move_epoch
            self.pending_move_epoch = None
            self.pending = None
            self.replies += 1
            data = response.get('result')
            code = _rfid_result_code(data)
            self.codes[code] = self.codes.get(code, 0) + 1
            self.unit.logger.debug('CC1 initial RFID %s CMD68 reply id=%d code=%s'
                                   % (self.lane.name, rid, code), only_debug=True)
            if (not self.blocked and not self.stopped):
                if (response.get('code') != 0 or not isinstance(data, dict)
                        or type(data.get('index')) is not int or data['index'] != self.slot):
                    self.stopped = True
                    self.reason = 'RFID response rejected or wrong slot'
                    return
                valid = _valid_initial_rfid(data,self.slot)
                moving = (self.active and request_epoch == self.move_epoch
                          and self.motion_stamp is not None
                          and self.now()-self.motion_stamp <= self.STATUS_AGE)
                self._note_scan_reply(code,data,valid,moving)
                if code == 4:
                    # Possible anticollision/CRC error; diagnostic only.
                    # Never treat it as proof of a second physical tag.
                    self.reason = 'RFID code 4; retry during rotation'
                    if self.active:
                        self.collision_seen = True
                    # One bounded burst per normal-rate collision reply.
                    # Fast replies never extend/re-arm it; even repeated code
                    # 4 must return to the ordinary interval before rearming.
                    # No timers: the existing guarded motion tick uses this
                    # absolute deadline; no additional window or timer.
                    if self.active and not self.last_sent_fast and self.now() >= self.fast_until:
                        self.fast_until = self.now() + self.FAST_WINDOW
                        self.fast_epoch = self.move_epoch
                        self.fast_code4 = self.fast_matches = self.fast_no_tags = 0
                        self.fast_had_reply = False
                        self.fast_bad = not moving
                        self.fast_windows += 1
                        self.unit.logger.debug('CC1 initial RFID %s CMD68 code 4; fast interval 100ms for 1s'
                                               % self.lane.name, only_debug=True)
                elif code in (1, 2) or code is None:
                    self.stopped = True
                    self.reason = 'RFID request rejected or malformed'
                else:
                    self.collect(valid)
            return
        if cmd != 6 or response.get('code') != 0:
            return
        # Reuse the native waiter/heartbeat replies, never issue a status poll.
        pending = rid in self.ace._pending
        matched = (self.ace._pending_cmd.get(rid) == 6 if pending else
                   rid in self.ace._async_ids and self.ace._quiet_request_methods.get(rid) == 'get_status')
        if not matched:
            return
        rows = self.note_status(response.get('result'))
        if not self.active or self.floor is None:
            return
        span = self.ace._next_request_id - self.floor
        ordinal = (rid - self.floor) & 0xffff
        if not self.ordinal < ordinal < span < 32768:
            return
        self.ordinal = ordinal
        self.motion_stamp = (self.now() if rows is not None
            and rows[self.slot]['status'] == 'ready'
            and rows[self.slot].get('slot_status') == 'feeding'
            and type(response['result'].get(RFID_FEED_KEY)) is int
            and response['result'][RFID_FEED_KEY] == self.slot else None)

    def expire(self):
        if self.pending is not None and self.now() >= self.pending[1]:
            # Leave native async bookkeeping intact so a late reply is routed
            # normally. Never turn optional read timeouts into motion retries.
            rid = self.pending[0]
            self.pending_move_epoch = None
            self.pending = None
            self.no_tag_run = 0
            self.fast_bad = True
            self.timeouts += 1
            self.unit.logger.debug('CC1 initial RFID %s CMD68 timeout id=%d; retry on confirmed feed'
                                   % (self.lane.name, rid), only_debug=True)

    def tick(self):
        try:
            self._tick()
        except Exception as exc:
            self.stopped = True
            self.reason = 'optional RFID scan failed: ' + str(exc)

    def _tick(self):
        # Called only by the existing waiter after its physical path guard.
        self.expire()
        now = self.now()
        fast = now < self.fast_until
        interval = self.FAST_INTERVAL if fast else self.INTERVAL
        if (not self.active or self.blocked or self.stopped
                or self.pending is not None
                or self.motion_stamp is None or now - self.motion_stamp > self.STATUS_AGE
                or now - self.last_sent < interval
                or not self.same_connection()):
            return
        # No optional RFID traffic while a print is actually running.
        if _rfid_job_active(self.unit):
            self.blocked = True
            self.data = None
            self.reason = 'print job active'
            return
        rid = self.ace._next_request_id & 0xffff
        if rid in self.ace._pending or rid in self.ace._async_ids:
            self.stopped = True
            self.reason = 'RFID request id unavailable'
            return
        self.last_sent = self.now()
        self.last_sent_fast = fast
        self.pending = (rid, self.last_sent + self.REPLY_TIMEOUT)
        self.pending_move_epoch = self.move_epoch
        self.attempts += 1
        if fast:
            self.fast_attempts += 1
        self.unit.logger.debug('CC1 initial RFID %s CMD68 async attempt=%d id=%d interval_ms=%d'
                               % (self.lane.name, self.attempts, rid, 100 if fast else 350), only_debug=True)
        try:
            self.ace.send_command_async('filament_identify', {'index': self.slot})
        except Exception as exc:
            self.pending = None
            self.pending_move_epoch = None
            self.stopped = True
            self.reason = 'optional RFID send failed: ' + str(exc)

    def result(self):
        self.end_move()
        self.expire()
        if _rfid_job_active(self.unit):
            self.blocked = True
            self.data = None
            self.reason = 'print job active'
        if self.blocked or self.stopped or not self.same_connection():
            return None
        if not self.candidates and self.pending is None:
            self.fallback = True
            try:
                self.collect(initial_rfid(self.ace, self.slot))
            except Exception as exc:
                self.stopped = True
                self.reason = 'optional RFID fallback failed: ' + str(exc)
        # Never block to wait for an outstanding reply. Existing stationary
        # checks may observe it; choose again immediately before publication.
        return self.choose()

    def summary(self):
        return ('motion requests=%d replies=%d timeouts=%d codes=%s; stationary fallback=%s; '
                'fast windows=%d fast requests=%d; last fast run code4=%d matches=%d no_tags=%d invalid=%s; '
                'neighbor nudge=%s discarded=%d; neighbor=%s occupied=%s changed=%s; '
                'candidates=%s appeared=%s restored=%s; %s'
                % (self.attempts,self.replies,self.timeouts,self.codes,self.fallback,
                   self.fast_windows,self.fast_attempts,self.fast_code4,self.fast_matches,self.fast_no_tags,self.fast_bad,
                   self.neighbor_nudge,self.discarded_for_nudge,self.neighbor,self.neighbor_occupied,
                   self.neighbor_changed,self.candidate_counts,sorted(self.appeared,key=repr),
                   self.restored,self.reason or ('valid tag' if self.data else 'reply still pending at park' if self.pending else 'no valid tag')))


def _rfid_catalog_sku(vendor, name):
    """Readable NFC identity; ASCII and <=16 bytes for ACE RFID's custom writer.

    No truncation or fuzzy matching. Ambiguity is checked across the catalog
    by the caller. Elegoo uses the explicit, stable short prefix ELE.
    """
    if any(not isinstance(v, str) or not v or len(v) > 128
           or v != v.strip() or not re.fullmatch(r'[A-Za-z0-9+._ -]+', v)
           for v in (vendor, name)):
        return None
    if vendor.startswith('__') or vendor.casefold() in ('constructor', 'prototype'):
        return None
    prefix = 'ELE' if vendor.casefold() == 'elegoo' else vendor
    sku = re.sub(r' +', '-', prefix + '-' + name).upper()
    return sku if len(sku) <= 16 else None


def _rfid_catalog_profile(data, paths=(
        '/etc/klipper/config/filament_catalog.json',
        '/etc/ace-fluidd-panel/web/filament_catalog.json')):
    """Resolve a unique readable catalog SKU from a stock-format NFC tag.

    Optional metadata only, using the existing user catalog if present.
    A bad/ambiguous catalog or tag cannot create a transport failure.
    No temperature, motion, scanner, mapping or polling changes.
    """
    sku = data.get('sku')
    if (data.get('version') != 101 or not isinstance(sku, str)
            or not re.fullmatch(r'[A-Za-z0-9._+-]{1,16}', sku)):
        return None
    sku = sku.upper()
    raw = data.get('raw')
    if not isinstance(raw, dict) or raw.get(12, raw.get('12', 0)) != 0:
        return None
    try:
        def unique_pairs(pairs):
            result = {}
            for k, v in pairs:
                if k in result:
                    raise ValueError('duplicate catalog key')
                result[k] = v
            return result
        for path in paths:
            if not os.path.lexists(path):
                continue
            # Never silently ignore an existing customized catalog.
            if (os.path.islink(path) or not os.path.isfile(path)
                    or os.path.getsize(path) > 2_000_000):
                return None
            with open(path, 'rb') as f:
                payload = f.read(2_000_001)
            if len(payload) > 2_000_000:
                return None
            catalog = json.loads(payload.decode('utf-8'), object_pairs_hook=unique_pairs)
            if not isinstance(catalog, dict) or not isinstance(catalog.get('Generic'), list) or not catalog['Generic']:
                return None
            matches = []
            for vendor, rows in catalog.items():
                if not isinstance(rows, list):
                    return None
                for row in rows:
                    if not isinstance(row, dict):
                        return None
                    if _rfid_catalog_sku(vendor, row.get('name')) == sku:
                        matches.append((vendor, row.get('name'), row.get('filament_id')))
            if len(matches) != 1:
                return None
            vendor, name, fid = matches[0]
            if any(not isinstance(v, str) or not v.strip() or len(v) > 128
                   or v != v.strip() or not all(c.isprintable() for c in v)
                   for v in (vendor, name)) or vendor.startswith('__') or vendor in ('constructor', 'prototype'):
                return None
            # The base material on the tag must agree with the catalog name;
            # e.g. PETG -> Rapid PETG, PLA+ -> Rapid PLA+, not PLA -> PLA-CF.
            if fid is None:
                fid = ''
            if (not isinstance(fid, str) or len(fid) > 128
                    or any(c.isspace() or not c.isprintable() for c in fid)):
                return None
            if not isinstance(data.get('type'), str) or not data['type']:
                return None
            tag_type = data['type'].casefold()
            if (' ' + tag_type + ' ') not in (' ' + name.casefold() + ' '):
                return None
            return vendor, name, fid
    except (OSError, ValueError, TypeError, RecursionError, KeyError):
        pass
    return None


def apply_initial_rfid(lane, data):
    if not data or lane.spool_id:
        return False
    # Preserve explicitly assigned product identity even for unknown tags.
    if any(getattr(lane, k, '') for k in ('spool_vendor', 'filament_name', 'filament_id')):
        return False
    profile = _rfid_catalog_profile(data)
    if profile:
        vendor, name, fid = profile
        lane.material = name  # same value as manual panel catalog selection
        lane.spool_vendor = vendor
        lane.filament_name = name
        lane.filament_id = fid
    else:
        lane.material = data['type']
    rgb = data.get('color')
    if data.get('colors_rgba') and isinstance(rgb, list) and len(rgb) == 3 and all(type(v) is int and 0 <= v <= 255 for v in rgb):
        lane.color = '#%02x%02x%02x' % tuple(rgb)
    return True


def initial_presence(status, mask):
    slots = status.get('slots', [])
    return (status.get(INITIAL_STATUS_KEY) is True and status.get('status') == 'ready'
            and type(mask) is int and 0 <= mask < (1 << 17) and len(slots) == 4
            and all(s.get('index') == i and s.get('slot_status') in ('ready', 'assisting')
                    and s.get('status') in ('empty', 'ready')
                    and (s['status'] == 'ready') == bool(mask & (1 << (4*i)))
                    for i, s in enumerate(slots)))


def initial_stationary_sample(unit, lane, ace, serial, loaded):
    _slot_operation_path(unit, ace, serial, loaded)
    if not unit._operation_active or lane.name == loaded:
        raise ValueError('initial feed requires owned operation and unloaded target')
    guard = lambda: _slot_operation_path(unit, ace, serial, loaded)
    mask = _eject_sensor_read(unit, ace, guard).get(SENSOR_MASK_KEY)
    status = _status_read(unit, ace, guard)
    _slot_operation_path(unit, ace, serial, loaded)
    other = unit._get_slot(loaded) if loaded is not None else None
    slot = unit._get_slot(lane.name)
    if (not unit._operation_active or type(mask) is not int or not 0 <= mask < (1 << 17)
            or not _stationary_target(status, slot, other)
            or any((status['slots'][i]['status'] == 'ready') != bool(mask & (1 << (4*i)))
                   for i in [slot] + ([] if other is None else [other]))):
        raise ValueError('initial stationary CMD6/73 not confirmed: '+str(status.get(INITIAL_DIAG_KEY)))
    if not mask & (1 << (4*unit._get_slot(lane.name))):
        raise ValueError('initial feed presence not confirmed')
    if loaded is not None and not mask & (1 << (4*unit._get_slot(loaded))):
        raise ValueError('loaded slot no longer present')
    return status


RFID_NEIGHBOR_SHIFT = 50
RFID_NEIGHBOR_TOLERANCE = 5
RFID_NEIGHBOR_SLIP_LIMIT = 5
RFID_NEIGHBOR_PARK_TOLERANCE = 5


class _RFIDNeighborInterrupt(Exception):
    """Leave the native waiter; caller must verify STOP and actual travel."""
    pass


def _rfid_neighbor_idle_job(unit):
    # New physical motion is opt-in by conditions, stricter than RFID reads:
    # never change a neighbor's park during an active/paused print.
    try:
        fn = unit.afc.function
        return not (fn.is_printing() or fn.in_print() or fn.is_paused()
                    or unit.afc.error_state or unit.afc.in_toolchange)
    except Exception:
        return False


def _rfid_nudge_candidate(unit, lane, rfid, loaded):
    # Only an initially staged, physically occupied spare lane.
    try:
        if (not _rfid_neighbor_idle_job(unit) or not unit._operation_active
                or rfid.blocked or rfid.stopped or rfid.neighbor_changed
                or rfid.neighbor_occupied is not True
                or not getattr(unit, '_cc1_auto_initial_distance', False)
                or getattr(unit, '_cc1_supply_session', None)):
            return None
        slot = unit._reader_sibling_slot(unit._get_slot(lane.name))
        if type(slot) is not int or not 0 <= slot < 4:
            return None
        neighbors = [l for name,l in unit.lanes.items() if unit._get_slot(name) == slot]
        if len(neighbors) != 1:
            return None
        n = neighbors[0]
        if (n is lane or n.name == loaded or n.tool_loaded or n.loaded_to_hub
                or n.raw_load_state is not True or n.prep_state is not True
                or (getattr(n.status,'name',None) != 'LOADED'
                    and getattr(n.status,'value',n.status) != 'Loaded')
                or n.name in getattr(unit, '_cc1_deferred_eject', ())
                or initial_length(unit,n) < RFID_NEIGHBOR_SHIFT + 2*INITIAL_MOTOR_TOLERANCE
                or not math.isfinite(unit.retract_speed) or unit.retract_speed < 1):
            return None
        return n
    except Exception:
        # Ownership/geometry unavailable: keep scanning, not a blind move.
        return None


def initial_feed(unit, lane, ace, serial, *, background=False):
    """Grip first, then encoder-targeted staging at normal speed.

    Never retry an uncertain move. CMD76 measures only the stopped target;
    an independent loaded slot may remain in native Feed Assist.
    """
    afc = unit.afc
    loaded = afc.current
    slot = unit._get_slot(lane.name)
    length = initial_length(unit, lane)
    maximum = lane.dist_hub
    position_tolerance = 10
    speed = min(50, int(unit.feed_speed))
    if speed < 1 or lane.tool_loaded or lane.loaded_to_hub or lane.raw_load_state or not lane.prep_state:
        raise ValueError('initial feed target not eligible')
    _slot_operation_path(unit, ace, serial, loaded)
    other = unit._get_slot(loaded) if loaded is not None else None
    def guard():
        _slot_operation_path(unit, ace, serial, loaded)
        # Do not interpret an unavailable sensor as a clear path. The common
        # hub is already occupied if another lane is loaded; in that case
        # the configured lane geometry and clearance reserve are essential.
        for state in (lane.hub_obj.state, lane.get_toolhead_pre_sensor_state()):
            if type(state) not in (bool, int) or state not in (0, 1):
                raise ValueError('initial feed sensor state unavailable')
    def stationary():
        return initial_stationary_sample(unit, lane, ace, serial, loaded)
    def row():
        guard()
        result = _status_read(unit, ace, guard, encoder=True)
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        rows = result.get(FEED_INFO_KEY)
        if not _valid_encoder_rows(rows):
            raise ValueError('initial CMD76 requires four verified rows')
        return dict(rows[slot])
    # The background worker already owns the independent slot. Use the
    # original native operation context, not the inter-operation wait gate.
    operation = unit._cc1_initial_native_operation if background else unit._operation
    with operation(), _InitialRFIDScan(unit, lane, ace, serial, slot) as rfid:
        started = False
        reverse = False
        previous = None
        shifted = None
        shifted_mm = 0
        nudge_handled = False
        neighbor_in_motion = None  # (slot, actual STOP method), only while uncertain
        def neighbor_guard(n):
            guard()
            if (not _rfid_neighbor_idle_job(unit) or not unit._operation_active
                    or unit.lanes.get(n.name) is not n or n.name == afc.current
                    or not n.prep_state or n.tool_loaded or n.loaded_to_hub
                    or (getattr(n.status,'name',None) != 'LOADED'
                        and getattr(n.status,'value',n.status) != 'Loaded')
                    or n.raw_load_state or rfid.neighbor_changed
                    or n.name in getattr(unit,'_cc1_deferred_eject',())):
                raise ValueError('RFID neighbor ownership/path changed')

        def neighbor_stationary(n):
            neighbor_guard(n)
            target_status = stationary()
            neighbor_status = initial_stationary_sample(unit,n,ace,serial,loaded)
            rfid.note_status(target_status)
            rfid.note_status(neighbor_status)
            neighbor_guard(n)

        def neighbor_rows(n):
            neighbor_stationary(n)
            rows = _status_read(unit,ace,lambda:neighbor_guard(n),encoder=True).get(FEED_INFO_KEY)
            if not _valid_encoder_rows(rows):
                raise ValueError('RFID neighbor encoder rows unavailable')
            return [dict(r) for r in rows]

        def neighbor_move(n, amount, retract):
            # No RFID-driven extra motion while either explicit motor is
            # active; no replay on a lost ACK. A persisted unstaged flag
            # protects the neighbor through a restart during this transaction.
            nonlocal neighbor_in_motion
            ns = unit._get_slot(n.name)
            rate = int(min(unit.retract_speed,75))  # existing eject speed ceiling
            if type(amount) is not int or not 1 <= amount <= RFID_NEIGHBOR_SHIFT+RFID_NEIGHBOR_TOLERANCE or rate < 1:
                raise ValueError('RFID neighbor movement outside bound')
            before = neighbor_rows(n)
            method = 'unwind_filament' if retract else 'feed_filament'
            stop_method = 'stop_unwind_filament' if retract else 'stop_feed_filament'
            params = {'index':ns,'length':amount,'speed':rate}
            if retract:
                params['mode'] = 'normal'
            def path():
                neighbor_guard(n)
                return False
            # A late target read crossing a neighbor movement cannot be
            # attributed to the old antenna situation. Leave native async IDs
            # alone, but retire any still-pending optional candidate locally.
            rfid.expire()
            if rfid.pending is not None:
                rfid.pending=None
                rfid.pending_move_epoch=None
                rfid.discarded_for_nudge+=1
                unit.logger.debug('CC1 initial RFID %s pending read discarded at neighbor move boundary'%
                                  lane.name,only_debug=True)
            neighbor_in_motion = (ns,stop_method)
            from extras.AFC_ACE2 import ACETimeoutError
            unit._last_move_error = None
            sent = afc.reactor.monotonic()
            def check():
                neighbor_guard(n)
                # The native waiter normally checks this fresh heartbeat;
                # a lost ACK skips that waiter but must not hide a real
                # firmware motor error during the recoverable RF movement.
                if (getattr(unit,'_hw_status_time',0) or 0) > sent:
                    frame=getattr(unit,'_cached_hw_status',None)
                    if unit._slot_in_error(frame,ns):
                        unit._note_move_error(frame,ns)
                        raise ValueError('RFID neighbor firmware movement error')
                if unit._last_move_error is not None:
                    raise ValueError('RFID neighbor firmware movement error')
            try:
                ace.send_command(method,params,timeout=2.)
            except ACETimeoutError:
                # A lost ACK is not a reason to replay an optional move.
                # Stop and prove the actual position below, or fail safely.
                completed = False
            else:
                completed = unit._wait_for_feed_complete(ns,amount,rate,
                             SimpleNamespace(get_toolhead_pre_sensor_state=path))
            check()
            if not completed:
                _cc1_stop_verified(unit,ace,ns,stop_method,check,
                    lambda:_cc1_stationary_read(unit,ace,ns,check,other=other))
                unit.logger.info('CC1 initial RFID %s: optional neighbor %s %s ACK/wait recovery; checking measured travel' %
                                 (lane.name,n.name,method))
            first=neighbor_rows(n)
            afc.reactor.pause(afc.reactor.monotonic()+.1)
            second=neighbor_rows(n)
            if (first[ns] != second[ns] or first[slot] != second[slot]
                    or first[slot] != before[slot] or first[ns] == before[ns]):
                raise ValueError('RFID neighbor stopped encoder position ambiguous')
            check()
            measured=first[ns]
            m,e=measured['length'], -measured['decoder'] if retract else measured['decoder']
            # The 50 mm request is a scan aid, not a required exact
            # displacement. A shorter, independently confirmed directional
            # movement is recoverable; even zero encoder travel is safe
            # when the changed counters and limited motor travel prove it.
            # Retain strict upper bounds and motor/encoder agreement.
            if (measured['steps'] <= 0 or not 0 <= m <= amount+RFID_NEIGHBOR_TOLERANCE
                    or not 0 <= e <= amount+RFID_NEIGHBOR_TOLERANCE
                    or abs(m-e)>RFID_NEIGHBOR_SLIP_LIMIT):
                raise ValueError('RFID neighbor encoder travel unsafe or unverified')
            if abs(e-amount)>RFID_NEIGHBOR_TOLERANCE:
                unit.logger.info('CC1 initial RFID %s: optional neighbor %s %s short (%d/%d mm); using measured displacement' %
                                 (lane.name,n.name,method,e,amount))
            neighbor_in_motion = None
            return e

        def do_nudge(n):
            nonlocal shifted, shifted_mm
            # Recheck at the actual stationary boundary, before invalidating
            # anything. A failed eligibility check simply keeps dev12 behavior.
            if not rfid.nudge_ready() or _rfid_nudge_candidate(unit,lane,rfid,loaded) is not n:
                rfid.neighbor_nudge = 'skipped; neighbor no longer eligible'
                return
            status=stationary()
            nstatus=initial_stationary_sample(unit,n,ace,serial,loaded)
            rfid.note_status(status);rfid.note_status(nstatus)
            if not rfid.nudge_ready() or _rfid_nudge_candidate(unit,lane,rfid,loaded) is not n:
                rfid.neighbor_nudge = 'skipped; neighbor changed at boundary'
                return
            unit.logger.info('CC1 initial RFID %s: fast scan confirmed neighbor shift condition (code4=%d matches=%d no_tags=%d)' %
                             (lane.name,rfid.fast_code4,rfid.fast_matches,rfid.fast_no_tags))
            shifted=n
            n._load_state=False
            afc.save_vars()
            shifted_mm=neighbor_move(n,RFID_NEIGHBOR_SHIFT,True)
            if shifted_mm == 0:
                # Verified zero encoder displacement: the neighbor is
                # already parked. Do not send an unnecessary return move.
                neighbor_stationary(n)
                n._load_state=True
                afc.save_vars()
                shifted=None
                rfid.neighbor_nudge='skipped; confirmed zero neighbor travel'
                return
            # Reuse the same simple no-tag/appearance rule after the
            # measured shift; pre-shift evidence is not post-shift evidence.
            rfid.start_shift()
            rfid.neighbor_nudge = 'retracted %d mm'%shifted_mm
            unit.logger.info('CC1 initial RFID %s: neighbor %s retracted %d mm'%
                             (lane.name,n.name,shifted_mm))

        try:
            def move_leg(request, move_speed, *, gripping=False, correcting=False, retract=False):
                nonlocal started, reverse, previous
                guard()
                before_move = stationary()
                rfid.note_status(before_move)
                started = True  # even a lost ACK requires a stop, never replay
                reverse = retract
                can_interrupt = False
                interrupt_neighbor = None
                move_started = None
                baseline = previous
                def path_changed():
                    nonlocal interrupt_neighbor, nudge_handled
                    guard()
                    if (can_interrupt and not gripping and not retract and not nudge_handled
                            and rfid.nudge_ready() and rfid.motion_stamp is not None
                            and afc.reactor.monotonic()-rfid.motion_stamp <= rfid.STATUS_AGE
                            and afc.reactor.monotonic()-move_started >= .25):
                        n = _rfid_nudge_candidate(unit,lane,rfid,loaded)
                        nudge_handled = True
                        if n is not None:
                            interrupt_neighbor=n
                            raise _RFIDNeighborInterrupt()
                        rfid.neighbor_nudge='skipped; neighbor not eligible'
                    rfid.tick()
                    return False
                method = 'unwind_filament' if retract else 'feed_filament'
                # First grip has no baseline in the existing normal path.
                # No extra read on success, and no replay if that ACK is lost.
                recovered = _cc1_free_ack(unit,slot,method,request,move_speed,guard,
                    path_changed,previous,encoder_limit=request+max(20,math.ceil(request*.05)),
                    sensor_referenced=False,other=other)
                if recovered is not None:
                    hit,m,e,previous = recovered
                    stationary()
                    if hit or (not correcting and not 0 < m <= request+INITIAL_MOTOR_TOLERANCE) or (not retract and e==0 and not gripping and not correcting):
                        raise ValueError('initial feed recovered travel outside envelope')
                    return m,-e if retract else e,previous,None
                rfid.begin_move(before_move, retract=retract)
                move_started = afc.reactor.monotonic()
                can_interrupt = True
                interrupted = False
                try:
                    completed = unit._wait_for_feed_complete(slot, request, move_speed,
                        SimpleNamespace(get_toolhead_pre_sensor_state=path_changed))
                except _RFIDNeighborInterrupt:
                    interrupted = True
                    completed = True
                finally:
                    can_interrupt = False
                    rfid.end_move()
                if interrupted:
                    # Do not use the native sensor-hit success path: this is
                    # intentional partial travel, not a reached physical sensor.
                    _cc1_stop_verified(unit,ace,slot,'stop_feed_filament',guard,
                        lambda:_cc1_stationary_read(unit,ace,slot,guard,other=other))
                if not completed:
                    _cc1_finish_after_wait(unit,ace,slot,
                        'stop_unwind_filament' if retract else 'stop_feed_filament',guard,
                        path_changed,previous,request,request+max(20,math.ceil(request*.05)),other=other)
                if unit._last_move_error is not None:
                    raise ValueError('initial feed did not finish')
                stationary()
                first = row()
                afc.reactor.pause(afc.reactor.monotonic()+.1)
                second = row()
                stationary()
                guard()
                m, e = first['length'], first['decoder']
                if (first != second or (retract and e > 0)
                        or (not retract and (e < 0 or (e == 0 and not gripping and not correcting)))):
                    raise ValueError('initial feed encoder position not confirmed')
                if not correcting and not 0 < m <= request + INITIAL_MOTOR_TOLERANCE:
                    raise ValueError('initial feed motor safety/slip limit')
                if interrupted and (baseline is None or second == baseline
                        or not 0 < m <= request+INITIAL_MOTOR_TOLERANCE
                        or not 0 < e <= m+max(20,math.ceil(m*.05))):
                    raise ValueError('RFID interrupted initial feed travel ambiguous')
                previous = second
                return m, e, second, interrupt_neighbor if interrupted else None

            def move(request, move_speed, *, gripping=False, correcting=False, retract=False):
                nonlocal nudge_handled
                m,e,second,n = move_leg(request,move_speed,gripping=gripping,
                                        correcting=correcting,retract=retract)
                if n is not None:
                    left=max(0,request-m)
                    if total_e+e>=maximum or total_e+e+left>=maximum:
                        raise ValueError('RFID interrupted feed outside hub geometry')
                    if left:
                        do_nudge(n)
                        if row()!=second:
                            raise ValueError('RFID neighbor disturbed initial feed target')
                        m2,e2,second,_=move_leg(left,move_speed,gripping=gripping,
                                               correcting=correcting,retract=retract)
                        m+=m2;e+=e2
                    else:
                        rfid.neighbor_nudge='skipped; forward leg already complete'
                elif gripping and rfid.nudge_ready() and not nudge_handled and total_e+e<length:
                    # Grip is a short finite leg; finish it normally rather
                    # than interrupt before the first encoder baseline exists.
                    nudge_handled=True
                    n=_rfid_nudge_candidate(unit,lane,rfid,loaded)
                    if n is not None:
                        do_nudge(n)
                        if row()!=second:
                            raise ValueError('RFID neighbor disturbed initial grip target')
                    else:
                        rfid.neighbor_nudge='skipped; neighbor not eligible'
                return m,e,second

            # The insert switch sits upstream of the drive gears. The first
            # motor travel may therefore be empty travel, not slipping filament.
            # Bound grip attempts independently from the encoder target. Each
            # attempt is a NEW finite, acknowledged move after verified idle;
            # never replay a command with an uncertain outcome.
            tolerance = INITIAL_MOTOR_TOLERANCE
            total_m = total_e = 0
            grip_confirmed = False
            def check_geometry():
                if total_e >= maximum or total_e < 0:
                    raise ValueError('initial feed encoder outside hub geometry (%g mm; hub %g mm)' % (total_e, maximum))

            for _ in range(3):
                request = min(120, length - total_e)
                m, e, second = move(request, speed, gripping=True)
                # Motor empty travel is allowed before capture. An implausibly
                # large encoder reading is still rejected, independent of target.
                if abs(m-request) > tolerance or e-m > max(20, math.ceil(m*.05)):
                    raise ValueError('initial grip movement not confirmed')
                total_m += m
                total_e += e
                check_geometry()
                if e >= 5 or total_e >= length:
                    grip_confirmed = True
                    break
            if not grip_confirmed:
                raise ValueError('initial feed: filament not gripped; insert fully and retry')

            def near_hub(request):
                # Retain the conservative physical hub approach calculation for
                # speed selection only. It is not a position acceptance limit.
                motor_upper = request + tolerance
                encoder_upper = motor_upper + max(20, math.ceil(motor_upper*.05))
                return total_e + encoder_upper > lane.dist_hub - INITIAL_APPROACH_CLEARANCE

            remaining = length - total_e
            if remaining > 0:
                margin = (math.ceil(remaining*.05) + tolerance if near_hub(remaining) else 0)
                if margin >= remaining:
                    request, main_speed = remaining, min(speed,10)
                else:
                    request, main_speed = remaining - margin, speed
                m, e, second = move(request, main_speed)
                total_m += m
                total_e += e
                check_geometry()
                slip_limit = max(20, math.ceil(m*.05))
                accepted = total_e >= length - position_tolerance
                first_limit = 60 if length <= 500 and accepted else slip_limit
                # No empty motor travel from the grip phase enters this check.
                if abs(m-e) > first_limit:
                    raise ValueError('initial feed motor safety/slip limit')
                if not accepted:
                    remaining = length - total_e
                    if (abs(m-request) > tolerance
                            or remaining > margin + slip_limit + tolerance):
                        raise ValueError('initial feed correction not safely bounded')
            # Correct either signed deviation, without motor-slip checks.
            # Bound the number of new, independently confirmed commands.
            max_chunks = 3 + math.ceil(abs(length - total_e) / (INITIAL_CORRECTION_MAX - 30))
            for _ in range(max_chunks):
                remaining = length - total_e
                if abs(remaining) <= position_tolerance:
                    break
                retract = remaining < 0
                correction = min(abs(remaining), INITIAL_CORRECTION_MAX)
                correction_speed = (min(speed, int(unit.retract_speed)) if retract
                                    else min(speed,10) if near_hub(correction) else speed)
                if correction_speed < 1:
                    raise ValueError('invalid initial correction speed')
                m2, e2, second = move(correction, correction_speed, correcting=True, retract=retract)
                total_m += -abs(m2) if retract else m2
                total_e += e2
                check_geometry()
            if abs(total_e - length) > position_tolerance:
                raise ValueError('initial feed encoder target not reached after bounded corrections')
            # Keep dev2's final position/connection checks, even with no tag.
            # Never overlap a still-pending live read with the static fallback.
            rfid.result()
            if rfid.collision_seen and not nudge_handled:
                rfid.neighbor_nudge=('skipped; no remaining forward leg' if rfid.nudge_ready()
                                     else 'skipped; fast window did not establish persistent interference')
            status = stationary()
            rfid.note_status(status)
            if row() != second:
                raise ValueError('unexpected motor activity during RFID read')
            rfid.expire()
            if shifted is not None:
                restored=neighbor_move(shifted,shifted_mm,False)
                # Allow one finite correction of a measured short return,
                # never a replay or a blind command. The target is already
                # parked and its encoder row must remain unchanged.
                if shifted_mm-restored > RFID_NEIGHBOR_PARK_TOLERANCE:
                    if row()!=second:
                        raise ValueError('RFID neighbor disturbed initial feed target')
                    unit.logger.info('CC1 initial RFID %s: optional neighbor %s return short; correcting measured %d mm' %
                                     (lane.name,shifted.name,shifted_mm-restored))
                    restored+=neighbor_move(shifted,shifted_mm-restored,False)
                if row()!=second:
                    raise ValueError('RFID neighbor disturbed initial feed target')
                neighbor_stationary(shifted)
                if abs(restored-shifted_mm)>RFID_NEIGHBOR_PARK_TOLERANCE:
                    # All moves are independently verified and the only
                    # possible residual is short of the original park.
                    # Keep that neighbor unavailable, but the now-confirmed
                    # target can still be published with manual settings.
                    if restored > shifted_mm:
                        raise ValueError('RFID neighbor park restoration not confirmed')
                    rfid.stopped=True
                    rfid.reason='optional RFID neighbor could not regain park; manual settings enabled'
                    rfid.neighbor_nudge='retracted %d restored %d mm; neighbor park incomplete'%(shifted_mm,restored)
                    try:
                        from extras.AFC_lane import AFCLaneState
                        shifted.status=AFCLaneState.ERROR
                    except Exception:
                        pass
                    unit.logger.error('CC1 RFID neighbor %s park unverified; unload and reinsert before use'%shifted.name)
                    # Its false staging flag was already persisted before
                    # retract. The target state is saved independently below.
                else:
                    # Publish the existing neighbor profile and verified
                    # park without changing its metadata.
                    shifted._load_state=True
                    afc.save_vars()
                    rfid.restored=True
                    rfid.neighbor_nudge='retracted %d restored %d mm'%(shifted_mm,restored)
                    unit.logger.info('CC1 initial RFID %s: neighbor %s park restored (%d/%d mm)'%
                                     (lane.name,shifted.name,restored,shifted_mm))
                shifted=None
            read = False
            if not rfid.blocked and not rfid.stopped and not _rfid_job_active(unit):
                try:
                    read = apply_initial_rfid(lane, rfid.choose())
                except Exception as exc:
                    unit.logger.info('CC1 initial RFID %s: optional metadata unavailable (%s); manual settings enabled' %
                                     (lane.name,exc))
            unit.logger.info('CC1 initial RFID %s: %s' % (lane.name, rfid.summary()))
            lane._load_state = True
            if not background:
                unit.lane_loaded(lane, force=True, gcmd='sub_command')
            lane.send_lane_data()
            afc.save_vars()
            unit.logger.info('CC1 initial feed %s: target=%dmm encoder=%dmm motor=%dmm; RFID %s' % (lane.name, length, total_e, total_m, 'read' if read else 'unavailable; manual settings enabled'))
        except Exception as exc:
            lane._load_state = False
            if shifted is not None:
                # The neighbor's staging flag was already persisted false.
                # Never guess its park or replay a possibly executed move.
                shifted._load_state=False
                if neighbor_in_motion is not None:
                    ns,stop_method=neighbor_in_motion
                    def stop_guard():
                        if not _encoder_connection(unit,ace,serial) or unit.printer.is_shutdown():
                            raise ValueError('RFID neighbor connection lost')
                    try:
                        _cc1_stop_verified(unit,ace,ns,stop_method,stop_guard,
                            lambda:_cc1_stationary_read(unit,ace,ns,stop_guard,other=other,allow_empty=True))
                    except Exception:
                        if background:
                            unit._cc1_initial_uncertain=(ace,serial,ns)
                try:
                    from extras.AFC_lane import AFCLaneState
                    shifted.status=AFCLaneState.ERROR
                except Exception:
                    pass
                try:
                    afc.save_vars()
                except Exception:
                    pass  # do not hide the original motion failure
                unit.logger.error('CC1 RFID neighbor %s park unverified; unload and reinsert before use'%
                                  shifted.name)
                exc=ValueError('%s; RFID neighbor %s park unverified; unload and reinsert'%
                               (exc,shifted.name))
            if started and unit._ace is ace and ace.connected and ace._serial is serial:
                try:
                    if reverse:
                        # Stop the actual unwind command, not a forward feed.
                        for _ in range(3):
                            if not _encoder_connection(unit, ace, serial):
                                raise ValueError('initial unwind connection lost')
                            ace.stop_unwind_filament(slot)
                            afc.reactor.pause(afc.reactor.monotonic() + .3)
                            status = _initial_stop_status(unit, ace, serial)
                            if _stationary_target(status, slot, other):
                                break
                        else:
                            raise ValueError('initial unwind STOP not confirmed')
                    else:
                        unit._stop_feed_at_sensor(slot)
                    if background:
                        status = _initial_stop_status(unit, ace, serial)
                        if not _stationary_target(status, slot, other):
                            raise ValueError('initial STOP not confirmed')
                except Exception:
                    if background and getattr(unit,'_cc1_initial_uncertain',None) is None:
                        unit._cc1_initial_uncertain = (ace, serial, slot)
            elif started and background and getattr(unit,'_cc1_initial_uncertain',None) is None:
                unit._cc1_initial_uncertain = (ace, serial, slot)
            raise exc


def _initial_stop_status(unit, ace, serial):
    def guard():
        if not _encoder_connection(unit, ace, serial) or unit.printer.is_shutdown():
            raise ValueError('initial feed connection lost')
    return _status_read(unit, ace, guard)


# Supply-length calibration (grip -> physical hub). Session reservation persists
# across Klipper restarts; an interrupted session can only be released after
# removing the selected filament and verifying a clear, stationary path.
def supply_marker(unit):
    return unit.afc.VarFile + '.cc1-supply-calibration'


def supply_restore(unit):
    try:
        with open(supply_marker(unit), 'r') as f:
            record = json.load(f)
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or record.get('lane') not in unit.lanes
            or not isinstance(record.get('id'), str)
            or not re.fullmatch('[a-f0-9]{32}', record['id'])
            or type(record.get('all_lanes')) is not bool):
        raise ValueError('Invalid interrupted supply calibration marker; inspect path')
    return dict(id=record['id'], lane=record['lane'], all_lanes=record['all_lanes'],
                state='interrupted', error='Restart interrupted calibration; remove selected filament and cancel')


def supply_public(unit):
    if unit is None or not getattr(unit, '_cc1_initial_bound', False):
        return None
    session = getattr(unit, '_cc1_supply_session', None)
    result = {'supported': True}
    if session:
        result.update({k: session[k] for k in ('id','lane','all_lanes','state','old',
                      'first','retract','approach','second','proposed','final_park','spool_metadata','error') if k in session})
    return result


def _supply_reserve(unit, session):
    # O_EXCL prevents two reservations and never overwrites an interrupted one.
    path = supply_marker(unit)
    fd, temp = tempfile.mkstemp(prefix='.cc1-supply-', dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump({k: session[k] for k in ('id','lane','all_lanes')}, f)
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, path)
        unit._cc1_supply_session = session
        # The reservation must survive sudden power loss before insertion.
        dfd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        os.unlink(temp)


def _supply_release(unit, session):
    if unit._cc1_supply_session is not session:
        raise ValueError('Supply calibration changed')
    os.unlink(supply_marker(unit))
    unit._cc1_supply_session = None


def _supply_guard(unit, ace, serial, *, clear_hub=None):
    afc = unit.afc
    if (not ace or not _encoder_connection(unit, ace, serial)
            or unit.printer.is_shutdown() or not afc.prep_done
            or unit.type != 'ACE2' or len(unit.lanes) != 4
            or set(unit.lanes) != set(afc.lanes) or len(afc.tools) != 1
            or any(afc.lanes[n] is not l for n,l in unit.lanes.items())
            or {unit._get_slot(n) for n in unit.lanes} != set(range(4))
            or afc.function.in_print() or afc.function.is_paused()
            or afc.function.is_printing(check_movement=True)
            or afc.current is not None or getattr(afc, 'current_loading', None) is not None
            or afc.error_state or afc.in_toolchange or afc.get_bypass_state()
            or getattr(afc, 'next_lane_load', None) is not None
            or getattr(afc, 'position_saved', False)
            or unit._feed_assist_active or unit._rollback_assist_active):
        raise ValueError('Supply calibration requires connected, healthy, unloaded idle AFC')
    hub = next(iter(unit.lanes.values())).hub_obj
    for lane in unit.lanes.values():
        t = lane.get_toolhead_pre_sensor_state()
        if (lane.hub_obj is not hub or not hub or not hub.switch_pin or hub.is_virtual_pin()
                or not lane._afc_prep_done or lane.extruder_obj not in afc.tools.values()
                or lane.tool_loaded or lane.extruder_obj.lane_loaded is not None
                or type(t) not in (bool,int) or t != 0
                or type(hub.state) not in (bool,int) or hub.state not in (0,1)
                or (clear_hub is not None and bool(hub.state) == clear_hub)):
            raise ValueError('Supply calibration requires confirmed physical path and clear toolhead')


def _supply_presence(unit, ace, serial, slot, guard):
    status = _status_read(unit, ace, guard)
    mask = _eject_sensor_read(unit, ace, guard).get(SENSOR_MASK_KEY)
    if (not _stationary_target(status, slot)
            or not initial_presence(status, mask)):
        raise ValueError('Supply calibration requires verified idle CMD6/73')
    return {name for name in unit.lanes if mask & (1 << (4*unit._get_slot(name)))}


def _supply_config(printer, unit, names):
    status = printer.lookup_object('configfile').get_status(unit.afc.reactor.monotonic())
    if status.get('save_config_pending'):
        raise ValueError('Pending SAVE_CONFIG changes; resolve first')
    path, raw = _main_config_bytes(printer)
    old = {n: unit.lanes[n].dist_hub for n in names}
    effective = {k.lower() for k in status.get('config', {})}
    for name, value in old.items():
        section = 'AFC_lane '+name
        if not math.isfinite(value) or value <= 0:
            raise ValueError('Invalid current hub length')
        # Reuse the existing local override machinery. An included section may
        # be overridden only if it exists in the effective configuration.
        _panel_settings_replace(raw, section, 'dist_hub', value, value, 'float',
                                allow_insert=section.lower() in effective)
    return path, raw, old


def supply_prepare(printer, unit, name, all_lanes):
    if unit._cc1_supply_session or unit._operation_active:
        raise ValueError('Supply calibration already reserved or motion active')
    lane = unit.lanes[name]
    ace = unit._ace
    serial = ace._serial if ace else None
    guard = lambda: _supply_guard(unit, ace, serial, clear_hub=True)
    with unit._operation():
        present = _supply_presence(unit, ace, serial, unit._get_slot(name), guard)
        if name in present or lane.prep_state or lane.loaded_to_hub or lane.raw_load_state:
            raise ValueError('Remove filament from the selected lane before preparing')
        names = sorted(unit.lanes) if all_lanes else [name]
        path, raw, old = _supply_config(printer, unit, names)
        guard()
        session = dict(id=uuid.uuid4().hex, state='prepared', lane=name,
                       all_lanes=all_lanes, old=old, path=path,
                       digest=hashlib.sha256(raw).hexdigest(), ace=ace, serial=serial,
                       other_present=present)
        _supply_reserve(unit, session)
    return session


def supply_result(first, retract, approach):
    if (any(type(x) not in (int,float) or not math.isfinite(x) or x <= 0
            for x in (first,retract,approach)) or retract >= first):
        raise ValueError('Invalid signed encoder measurement')
    second = first - retract + approach
    proposed = (first + second) / 2
    if not 50 <= proposed <= 3000:
        raise ValueError('Measured hub length outside supported 50–3000 mm')
    return dict(first=first, retract=retract, approach=approach, second=second, proposed=proposed)


# Independent hardware-test envelope, not derived from the configured dist_hub.
SUPPLY_ENCODER_LIMIT = 3000
SUPPLY_REQUEST_LIMIT = 3600
SUPPLY_FIRST_REQUEST = 2000
SUPPLY_NEXT_REQUEST = 250


def _parked_spool_metadata(unit, lane, ace, present, stationary, row):
    """Finish the non-motion part of insertion; never call native insert macros.

    Preserve existing explicit/remembered spool data and the global scanner
    queue (calibration is not a scanner assignment). Use the same optional
    static RFID reader and validated tag parser as initial_feed().
    """
    stationary()
    slot = unit._get_slot(lane.name)
    assigned = bool(lane.spool_id is not None or lane.material or lane.color or lane.weight)
    data = None
    if assigned:
        reason = 'existing spool data preserved'
    elif _rfid_job_active(unit):
        reason = 'print job active; manual settings enabled'
    else:
        before = row()
        data = initial_rfid(ace, slot)
        stationary()
        if row() != before:
            raise ValueError('unexpected motor activity during parked RFID read')
        stationary()
        reason = 'unavailable; manual settings enabled'
        if data is not None:
            try:
                sibling = unit._reader_sibling_slot(slot)
                occupied = (any(unit._get_slot(n) == sibling for n in present)
                            if type(sibling) is int and 0 <= sibling < 4 and sibling != slot else None)
            except Exception:
                occupied = None
            reference = _rfid_neighbor_reference(unit,slot,occupied)
            try:
                data, reason = _rfid_select_candidate(reference, [data])
            except Exception as exc:
                data, reason = None, 'optional RFID selection failed: ' + str(exc)
    if not assigned:
        spool = unit.afc.spool
        if spool.next_spool_id is None:
            # Native default initialization has no motion and no async spool
            # lookup when there is no queued spool ID.
            spool._set_values(lane, gcmd='sub_command')
        else:
            # Do not consume a scanner assignment intended for another lane.
            lane.auto_switch_triggered = False
        # Native remember_spool may suppress initialization even when there
        # is nothing to remember; also cover a deliberately untouched queue.
        # Only an entirely blank lane reaches this fallback.
        if not (lane.spool_id is not None or lane.material or lane.color or lane.weight):
            lane.material = unit.afc.default_material_type
            lane.color = '#000000'
            lane.weight = 1000
        if apply_initial_rfid(lane, data):
            reason = 'read'
    # Persist the verified park and metadata even if an optional LED or
    # Moonraker notification fails. A publication failure is not a motion fault.
    unit.afc.save_vars()
    warnings = []
    for label, notify in (('LED', lambda: unit.lane_loaded(lane, force=True, gcmd='sub_command')),
                          ('Moonraker', lane.send_lane_data)):
        try:
            notify()
        except Exception as exc:
            warnings.append('%s: %s' % (label, exc))
            unit.logger.error('CC1 parked spool %s publication failed: %s' % (lane.name, warnings[-1]))
    unit.logger.info('CC1 parked spool %s: RFID %s' % (lane.name, reason))
    result = dict(lane=lane.name, rfid=reason, material=lane.material,
                  color=lane.color, weight=lane.weight)
    if warnings:
        result['warnings'] = warnings
    return result


def refresh_parked_spool(unit, name):
    """Explicit metadata-only repair for a confirmed parked lane from dev69."""
    from extras.AFC_lane import AFCLaneState
    lane = unit.lanes[name]
    if (getattr(unit, '_cc1_supply_session', None) or unit._operation_active
            or not lane.prep_state or not lane.loaded_to_hub
            or lane.status != AFCLaneState.LOADED):
        raise ValueError('Metadata refresh requires confirmed parked lane and no calibration')
    ace = unit._ace
    serial = ace._serial if ace else None
    slot = unit._get_slot(name)
    guard = lambda: _supply_guard(unit, ace, serial, clear_hub=True)
    with unit._operation():
        present = _supply_presence(unit, ace, serial, slot, guard)
        def stationary():
            if (name not in present or not lane.prep_state or not lane.loaded_to_hub
                    or _supply_presence(unit, ace, serial, slot, guard) != present):
                raise ValueError('Parked lane presence changed')
            guard()
        def row():
            data = _status_read(unit, ace, guard, encoder=True)
            rows = data.get(FEED_INFO_KEY)
            if not _valid_encoder_rows(rows):
                raise ValueError('Verified signed CMD76 encoder data required')
            return dict(rows[slot])
        return _parked_spool_metadata(unit, lane, ace, present, stationary, row)


def supply_measure(unit, session, progress=None):
    """Measure from the ACE inlet to the external hub sensor, not a CFG length.

    CMD76 contains signed per-movement counters. Only confirmed, stationary
    segments may contribute to the sum. A new segment is not a replay.
    """
    from extras.AFC_lane import AFCLaneState
    if unit._cc1_supply_session is not session or session['state'] != 'prepared':
        raise ValueError('Supply calibration not prepared')
    lane = unit.lanes[session['lane']]
    name = lane.name
    ace, serial = session['ace'], session['serial']
    slot, hub = unit._get_slot(name), lane.hub_obj
    guard = lambda: _supply_guard(unit, ace, serial)
    def stationary(expected=None):
        guard()
        hit = bool(hub.state)
        if expected is not None and hit != expected:
            raise ValueError('Unexpected hub sensor state (expected %s, got %s)' % (expected, hit))
        if _supply_presence(unit, ace, serial, slot, guard) != session['other_present'] | {name}:
            raise ValueError('Slot presence changed during supply calibration')
        if bool(hub.state) != hit:
            raise ValueError('Hub sensor changed while reading idle state')
        return hit
    stationary(False)
    park = int(hub.hub_clear_move_dis)
    fast = int(min(unit.feed_speed, unit.max_feed_speed))
    rate = int(min(unit.load_approach_speed, unit.max_feed_speed))
    retract_rate = int(min(unit.retract_speed, unit.max_feed_speed))
    if not (1 <= park < SUPPLY_ENCODER_LIMIT and all(1 <= v <= 100 for v in (fast,rate,retract_rate))):
        raise ValueError('Invalid supply calibration speeds or park distance')
    reactor = unit.afc.reactor
    session['state'] = 'running'
    phase = 'first approach'
    last_row = None
    park_tolerance = 5  # Same as the normal adaptive unload park.
    def row():
        data = _status_read(unit, ace, guard, encoder=True)
        rows = data.get(FEED_INFO_KEY)
        if not _valid_encoder_rows(rows):
            raise ValueError('Verified signed CMD76 encoder data required')
        _remember_encoder_sample(unit, ace, serial, data)
        return dict(rows[slot])
    def move(request, reverse, step, *, speed, stop_on_clear=False, start_hub=None,
             park_remaining=None):
        nonlocal last_row
        def park_path():
            guard()
            if hub.state:
                raise ValueError('Supply final park path occupied')
            return False
        stationary(reverse if start_hub is None else start_hub)
        if park_remaining is not None:
            park_path()
        if progress:
            progress(name, step, 5)
        if park_remaining is not None:
            park_path()
        started = True
        try:
            if reverse:
                ace.unwind_filament(slot, request, speed)
            else:
                ace.feed_filament(slot, request, speed)
            def sensor():
                if park_remaining is not None:
                    return park_path()
                guard()
                return not bool(hub.state) if stop_on_clear else not reverse and bool(hub.state)
            if (not unit._wait_for_feed_complete(slot, request, speed,
                    SimpleNamespace(get_toolhead_pre_sensor_state=sensor))
                    or unit._last_move_error is not None):
                raise ValueError('Supply movement not confirmed')
            # A completed forward move with a clear sensor is normal. Read
            # encoder before deciding if another finite segment is needed.
            hit = stationary()
            first = row()
            reactor.pause(reactor.monotonic()+.1)
            second = row()
            stationary(hit)
            m, e = abs(first['length']), first['decoder']
            distance = -e if reverse else e
            unit.logger.info('Supply calibration %s %s: request=%d motor=%g encoder=%g hub=%s' %
                             (name, phase, request, m, e, hit))
            minimum = 0 if stop_on_clear or not reverse else 1
            if park_remaining is not None:
                # CMD76 is per move, not an absolute position. Reuse the
                # already measured preceding row; never credit stale data.
                park_path()
                if (first != second or last_row is None or first == last_row
                        or not _cc1_encoder_progress_valid(request, m, distance)
                        or distance > min(request + 10, park_remaining + park_tolerance)):
                    raise ValueError('Supply final park encoder movement not confirmed')
            elif (first != second or not minimum <= m <= request+10 or not minimum <= distance <= request+10
                    or reverse and not stop_on_clear and abs(distance-request) > INITIAL_MOTOR_TOLERANCE
                    or not reverse and (m <= 0 or hit and distance <= 0)):
                raise ValueError('Supply encoder movement not confirmed')
            if reverse and hit:
                raise ValueError('Hub sensor still occupied after retract')
            last_row = second
            started = False
            return distance, hit
        finally:
            if started and _encoder_connection(unit, ace, serial):
                try:
                    if reverse:
                        ace.stop_unwind_filament(slot)
                    else:
                        unit._stop_feed_at_sensor(slot)
                except Exception:
                    unit.logger.error('Supply calibration STOP unconfirmed; inspect path')
    def seek(step, first_request, first_speed, encoder_limit, request_limit):
        total = requested = zero_count = 0
        while total < encoder_limit and requested < request_limit:
            request = int(min(first_request if requested == 0 else SUPPLY_NEXT_REQUEST,
                              encoder_limit-total, request_limit-requested))
            if request < 1:
                break
            distance, hit = move(request, False, step,
                                 speed=first_speed if requested == 0 else rate)
            requested += request
            total += distance
            unit.logger.info('Supply calibration %s %s: total encoder=%g mm, requested=%d mm' %
                             (name, phase, total, requested))
            if total > encoder_limit:
                raise ValueError('Independent encoder search limit exceeded (%g mm)' % total)
            if hit:
                return total
            zero_count = zero_count+1 if distance == 0 else 0
            if zero_count >= 2:
                raise ValueError('No encoder progress in two confirmed segments')
        raise ValueError('Hub sensor not reached within independent search limit (encoder=%g mm, requested=%d mm)' % (total, requested))
    try:
        with unit._cc1_initial_native_operation():
            lane._load_state = False
            lane.loaded_to_hub = False
            first = seek(1, SUPPLY_FIRST_REQUEST, fast, SUPPLY_ENCODER_LIMIT, SUPPLY_REQUEST_LIMIT)
            phase = 'park retract'
            retract, _ = move(park, True, 2, speed=retract_rate)
            phase = 'second approach'
            # A re-approach begins at the measured park position. Independent
            # extra travel allowance protects against a missing sensor signal.
            second_limit = min(SUPPLY_ENCODER_LIMIT, park+300)
            approach = seek(3, park+50, rate, second_limit, second_limit+100)
            result = supply_result(first, retract, approach)
            phase = 'clear sensor'
            move(park, True, 4, speed=min(rate,retract_rate), stop_on_clear=True)
            phase = 'final park'
            final_park, _ = move(park, True, 5, speed=retract_rate, start_hub=False,
                                 park_remaining=park)
            if final_park < park - park_tolerance:
                initial_sample = (park, abs(last_row['length']), final_park)
                def park_correct(d, remaining):
                    nonlocal final_park
                    e, _ = move(d, True, 5, speed=min(rate, retract_rate),
                                start_hub=False, park_remaining=remaining)
                    final_park += e
                    return False, (d, abs(last_row['length']), e)
                # Reuse the normal bounded adaptive park correction. No
                # reversal across the hub reference and no replay on errors.
                ok, _ = _cc1_recovery(unit, park, [initial_sample], park_correct,
                                      tolerance=park_tolerance)
                if not ok:
                    raise ValueError('Supply final park not reached within recovery budget')
            if abs(final_park - park) > park_tolerance:
                raise ValueError('Supply final park encoder position not confirmed')
            stationary(False)
            unit.logger.info('Supply calibration %s final park verified: target=%g encoder_total=%g mm' %
                             (name, park, final_park))
            lane.prep_state = True
            lane.status = AFCLaneState.LOADED
            unit._set_hub_state(lane, False)
            lane.loaded_to_hub = True
            unit._hub_load_suppressed.add(name)
            phase = 'parked spool metadata'
            metadata = _parked_spool_metadata(unit, lane, ace, session['other_present'] | {name},
                                             lambda: stationary(False), row)
            session.update(result, final_park=final_park, spool_metadata=metadata, state='ready')
            unit.logger.info('Supply calibration %s complete: %s' % (name, result))
    except Exception as exc:
        lane.loaded_to_hub = False
        lane._load_state = False
        error = '%s: %s' % (phase, exc)
        session.update(state='failed', error=error)
        unit.logger.error('Supply calibration %s failed: %s' % (name, error))
        raise ValueError(error) from exc
    return session


def supply_cancel(unit, session):
    # For failed/interrupted/prepared sessions the selected filament must be
    # removed before releasing the staging reservation. A confirmed parked
    # result can be discarded without retracting it again.
    lane = unit.lanes[session['lane']]
    ace = unit._ace
    serial = ace._serial if ace else None
    guard = lambda: _supply_guard(unit, ace, serial, clear_hub=True)
    with unit._cc1_initial_native_operation():
        present = _supply_presence(unit, ace, serial, unit._get_slot(lane.name), guard)
        if lane.name in present and not (session['state'] == 'ready'
                and session.get('ace') is ace and session.get('serial') is serial
                and lane.loaded_to_hub):
            raise ValueError('Remove selected filament before cancelling; automatic staging remains disabled')
        if lane.name not in present:
            from extras.AFC_lane import AFCLaneState
            lane.prep_state = False
            lane.loaded_to_hub = False
            lane._load_state = False
            lane.status = AFCLaneState.NONE
            unit.afc.save_vars()
        _supply_release(unit, session)


def supply_save(printer, unit, session):
    lane = unit.lanes[session['lane']]
    ace, serial = session['ace'], session['serial']
    guard = lambda: _supply_guard(unit, ace, serial, clear_hub=True)
    with unit._cc1_initial_native_operation():
        present = _supply_presence(unit, ace, serial, unit._get_slot(lane.name), guard)
        if present != session['other_present'] | {lane.name} or not lane.loaded_to_hub:
            raise ValueError('Calibrated park or other lane presence changed')
        if session['state'] == 'applied':
            path, raw = _main_config_bytes(printer)
            if path != session['path'] or hashlib.sha256(raw).hexdigest() != session['applied_digest']:
                raise ValueError('Saved CFG changed; inspect before restart')
            return
        path, raw, old = _supply_config(printer, unit, session['old'])
        if path != session['path'] or hashlib.sha256(raw).hexdigest() != session['digest'] or old != session['old']:
            raise ValueError('Configuration changed; repeat calibration')
        value = session['proposed']
        max_initial = initial_limit((value if n in old else l.dist_hub for n,l in unit.lanes.items()),
                                    lane.hub_obj.hub_clear_move_dis,
                                    reserve=INITIAL_PARK_RESERVE if getattr(unit, '_cc1_auto_initial_distance', False) else 0)
        if not getattr(unit, '_cc1_auto_initial_distance', False) and unit.stage_initial_dist > max_initial:
            raise ValueError('Measured length requires shorter initial feed (maximum %d mm); no config changed' % max_initial)
        updated = raw
        effective = {k.lower() for k in printer.lookup_object('configfile').get_status(unit.afc.reactor.monotonic()).get('config',{})}
        for name, before in old.items():
            section = 'AFC_lane '+name
            updated,_ = _panel_settings_replace(updated, section, 'dist_hub', before, value, 'float',
                                                allow_insert=section.lower() in effective)
        guard()
        if updated != raw:
            session['backup'] = _write_reviewed_config(path, raw, updated)
        session.update(state='applied', applied_digest=hashlib.sha256(updated).hexdigest())
        # The command handler releases the reservation only immediately before RESTART.


def _bind_initial_transport_gate(unit):
    """Serialize staging with native AFC transport, not ordinary print G-code.

    Native entry points remain authoritative. The wrapper only waits while a
    finite initial feed owns the unit. Nested native calls remain legal.
    """
    afc = unit.afc
    reactor = afc.reactor
    unit._cc1_initial_active = None
    unit._cc1_initial_uncertain = None
    unit._cc1_native_depth = 0
    unit._cc1_initial_native_operation = unit._operation

    def wait_initial():
        if getattr(unit, '_cc1_supply_session', None):
            raise ValueError('Finish or cancel ACE supply calibration first')
        while unit._cc1_initial_active is not None:
            if unit.printer.is_shutdown():
                raise ValueError('printer shutdown while waiting for initial feed')
            reactor.pause(reactor.monotonic() + .1)
        if getattr(unit, '_cc1_supply_session', None):
            raise ValueError('Finish or cancel ACE supply calibration first')
        uncertain = unit._cc1_initial_uncertain
        if uncertain is not None:
            ace, serial, slot = uncertain
            if not _encoder_connection(unit, ace, serial):
                deadline=reactor.monotonic()+sum(_CC1_ACK_TIMEOUTS)
                while unit._ace is ace and not ace.connected and reactor.monotonic()<deadline and not unit.printer.is_shutdown():
                    reactor.pause(min(deadline,reactor.monotonic()+.1))
                if unit._ace is not ace or not ace.connected or ace._serial is None:
                    raise ValueError('previous initial feed stop unconfirmed; check connection')
                serial=ace._serial
            other = unit._get_slot(afc.current) if afc.current is not None else None
            if other==slot:
                raise ValueError('uncertain initial feed target is now loaded')
            target=next((l for l in unit.lanes.values() if unit._get_slot(l.name)==slot),None)
            if target is None or target.tool_loaded or target.loaded_to_hub or target.raw_load_state:
                raise ValueError('uncertain initial feed lane ownership changed')
            for i in range(2):
                status = _initial_stop_status(unit, ace, serial)
                if not _stationary_target(status,slot,other):
                    raise ValueError('previous initial feed stop unconfirmed; inspect path')
                if i==0:
                    reactor.pause(reactor.monotonic()+.1)
            unit._cc1_initial_uncertain = None
            unit.logger.debug('CC1 previous initial feed stopped; target remains unstaged',only_debug=True)

    def gate(method):
        @wraps(method)
        def native(*args, **kwargs):
            unit._cc1_native_depth += 1
            try:
                try:
                    wait_initial()
                except Exception as exc:
                    if afc.function.in_print() and not unit.printer.is_shutdown():
                        afc.error.AFC_error('CC1 transport unavailable: '+str(exc),pause=True,
                                            gcmd=kwargs.get('gcmd','sub_command'))
                        if getattr(method,'__name__','') == 'LANE_UNLOAD' and afc.in_toolchange:
                            raise
                        return False
                    raise
                return method(*args, **kwargs)
            finally:
                unit._cc1_native_depth -= 1
        return native

    # The core's CHANGE_TOOL may perform a Quick Pull or stop assist before
    # unit._operation() is entered, so serialize at the outer native entry.
    for name in ('CHANGE_TOOL', 'TOOL_LOAD', 'TOOL_UNLOAD', 'LANE_UNLOAD'):
        method = getattr(afc, name, None)
        if callable(method):
            setattr(afc, name, gate(method))

    # Other native explicit movements (e.g. lane_move) already use this
    # context manager. Staging itself calls the saved original above.
    from contextlib import contextmanager
    @contextmanager
    def operation():
        unit._cc1_native_depth += 1
        try:
            wait_initial()
            with unit._cc1_initial_native_operation():
                yield
        finally:
            unit._cc1_native_depth -= 1
    unit._operation = operation

def bind_runout_scope(unit):
    """Keep the native runout policy, scoped to the currently tooled lane.

    Native ACE.check_runout only checks whether a print is running. An
    empty transition on a spare slot must instead follow the original
    non-runout removal path (inventory, lane state, save_vars), without
    unloading the toolhead, changing the active spool or pausing a print.
    The actual loaded lane still uses native runout/infinite-spool logic.
    """
    native_check = unit.check_runout

    @wraps(native_check)
    def check_runout(self, lane):
        if lane.name != self.afc.current or not lane.tool_loaded:
            return False
        return native_check(lane)

    unit.check_runout = MethodType(check_runout, unit)


def bind_initial_feed(unit, *, auto_distance=False):
    """Bind staging; production enables per-lane geometry by default in CC1 config.

    Explicit manual mode preserves the legacy stage_initial_dist behavior.
    """
    unit._cc1_auto_initial_distance = auto_distance
    if not unit.skip_factory_autostage or unit._unit_load_to_hub is not False:
        raise ValueError('CC1 initial feed requires skip_factory_autostage True and load_to_hub False')
    if (len(unit.lanes) != 4 or set(unit._slot_map.values()) != set(range(4))
            or set(unit.lanes) != set(unit.afc.lanes) or len(unit.afc.tools) != 1):
        raise ValueError('CC1 initial feed requires one four-slot ACE2 and one toolhead')
    for lane in unit.lanes.values():
        initial_length(unit, lane)
        if unit._is_virtual_hub(lane) or not lane.hub_obj.switch_pin or lane.load_to_hub:
            raise ValueError('initial feed requires physical hub and disabled global staging')
    from extras.AFC_lane import AFCLaneState
    original_sync = unit._sync_slot_states
    original_dispatch = unit._dispatch_load_runout
    unit._cc1_supply_session = supply_restore(unit)
    original_hub = unit._set_hub_state
    original_test = unit.system_Test
    # Native state file only; do not infer position from presence at startup.
    try:
        with open(unit.afc.VarFile+'.unit') as f:
            saved = json.load(f).get(unit.name,{})
            if not isinstance(saved,dict): saved = {}
    except (OSError, ValueError, TypeError, AttributeError):
        saved = {}
    armed = set()
    empty_seen = set()
    pending = {}  # insertion order; verified empty -> occupied on the same connection
    scheduled = [False]
    connection = [None]
    settle_until = [0.]
    def follows(self, lane):
        return bool(lane.loaded_to_hub)
    def hub(self, lane, state):
        lane._load_state = False
        return original_hub(lane,state)
    def system_test(self, lane, *args, **kwargs):
        result = original_test(lane,*args,**kwargs)
        prior = saved.pop(lane.name,{})
        if (result and isinstance(prior,dict) and lane.prep_state and not lane.loaded_to_hub and not lane.tool_loaded
                and prior.get('prep') is True and prior.get('load') is True
                and prior.get('loaded_to_hub') is False and prior.get('tool_loaded') is False
                and prior.get('status') == 'Loaded'):
            lane._load_state = True
        return result
    def dispatch(self, lane, eventtime, load_state, gcmd):
        if lane.name in getattr(self, '_cc1_deferred_eject', ()):
            # This is the exhausted spool tail, not a new insertion.
            # Native status sync still updates physical prep/park flags.
            # A verified manual eject clears the reminder and this guard.
            return
        session = getattr(self, '_cc1_supply_session', None)
        if session and session['lane'] == lane.name:
            # Calibration insertion/removal is not a spool change. Avoid native
            # RFID, spool resets and post-insert macros; keep local prep status.
            lane.status = AFCLaneState.LOADED if load_state else AFCLaneState.NONE
            if not load_state or session['state'] not in ('ready','applied'):
                lane.loaded_to_hub = False
                lane._load_state = False
            self.afc.save_vars()
            return
        return original_dispatch(lane, eventtime, load_state, gcmd=gcmd)
    def sync(self, status, gcmd):
        ace = self._ace
        serial = ace._serial if ace else None
        if connection[0] is not serial:
            settle_until[0] = self.afc.reactor.monotonic() + 5.
        if not serial or connection[0] is not serial:
            armed.clear()
            pending.clear()
            empty_seen.clear()
        elif self._prev_states_stale:
            # Native operations deliberately invalidate their previous status.
            # Retain known empty spare slots so insertion during another
            # staging operation is picked up once the heartbeat resumes.
            empty_seen.clear()
        connection[0] = serial
        slots = status.get('slots',[])
        mask = self._cached_sensor_state.get(SENSOR_MASK_KEY)
        complete = initial_presence(status, mask)
        self._cc1_initial_debug = {
            'validation': status.get(INITIAL_DIAG_KEY, 'missing CMD6 marker'),
            'mask': mask, 'consistent': complete, 'prep_done': self.afc.prep_done,
            'stale': self._prev_states_stale, 'armed': sorted(armed),
            'settling': self.afc.reactor.monotonic() < settle_until[0],
            'pending': sorted(pending),
        }
        ready = []
        if (complete and not self._prev_states_stale and self.afc.prep_done
                and self.afc.reactor.monotonic() >= settle_until[0]):
            for lane in self.lanes.values():
                if lane.name in getattr(self, '_cc1_deferred_eject', ()):
                    pending.pop(lane.name, None)
                    armed.discard(lane.name)
                    empty_seen.discard(lane.name)
                    continue
                slot = self._get_slot(lane.name)
                present = slots[slot]['status']=='ready'
                sensed = bool(mask & (1<<(4*slot)))
                if not present and not sensed and not lane.tool_loaded:
                    pending.pop(lane.name, None)
                    if lane.name in empty_seen:
                        lane._load_state = False
                        armed.add(lane.name)
                    empty_seen.add(lane.name)
                elif present and sensed and lane.name in armed:
                    armed.discard(lane.name)
                    empty_seen.discard(lane.name)
                    if (not lane.raw_load_state and not lane.loaded_to_hub and not lane.tool_loaded
                            and lane.name not in pending and lane._afc_prep_done):
                        ready.append(lane)
                elif present:
                    empty_seen.discard(lane.name)
        if not complete:
            empty_seen.clear()
        original_sync(status,gcmd)
        self._cc1_initial_debug['armed'] = sorted(armed)
        self._cc1_initial_debug['scheduled'] = [l.name for l in ready]
        session = getattr(self, '_cc1_supply_session', None)
        for lane in ready:
            if not session or lane.name != session['lane']:
                pending[lane.name] = (ace, serial)
        if session:
            pending.pop(session['lane'], None)
            return
        if not complete or not pending or scheduled[0]:
            return
        scheduled[0] = True

        def run(eventtime):
            try:
                # Claim exactly one insertion at a G-code boundary. Holding
                # this mutex for the full 1600 mm motion would starve a live
                # print of normal G-code. Release it before serial motion.
                with self.printer.lookup_object('gcode').get_mutex():
                    if (self._operation_active or self._cc1_initial_active is not None
                            or getattr(self, '_cc1_supply_session', None)
                            or self._cc1_native_depth or self.afc.in_toolchange
                            or self.printer.is_shutdown()
                            or getattr(self.afc, 'current_state', 'Idle') not in ('Idle','Error')
                            or (self.afc.error_state and not self.afc.function.is_paused())
                            or self._cc1_initial_uncertain is not None):
                        return  # native heartbeat will retry the pending queue
                    name = next(iter(pending), None)
                    if name is None:
                        return
                    queued_ace, queued_serial = pending[name]
                    lane = self.lanes[name]
                    if (name in getattr(self, '_cc1_deferred_eject', ())
                            or not _encoder_connection(self, queued_ace, queued_serial)
                            or lane.status != AFCLaneState.LOADED or not lane.prep_state
                            or lane.tool_loaded or lane.loaded_to_hub or lane.raw_load_state):
                        pending.pop(name, None)
                        return
                    # Initial validation after claim is performed by initial_feed.
                    self._cc1_initial_active = name
                    pending.pop(name, None)
                error = None
                try:
                    initial_feed(self, lane, queued_ace, queued_serial, background=True)
                except Exception as exc:
                    error = exc
                    lane._load_state = False
                    lane.status = AFCLaneState.ERROR
                finally:
                    self._cc1_initial_active = None
                # LED/error callbacks may run native G-code. Release staging
                # ownership BEFORE acquiring its mutex to avoid a deadlock
                # with a toolchange already waiting at the native entry gate.
                with self.printer.lookup_object('gcode').get_mutex():
                    if error is not None:
                        self.afc.error.handle_lane_failure(lane, 'CC1 initial feed: '+str(error),
                            pause=self._cc1_initial_uncertain is not None and self.afc.function.is_printing(),
                            gcmd='sub_command')
                        self.afc.save_vars()
                    elif lane.raw_load_state and not lane.tool_loaded and not lane.loaded_to_hub:
                        self.lane_loaded(lane, force=True, gcmd='sub_command')
            finally:
                scheduled[0] = False
        self.afc.reactor.register_callback(run)
    _bind_initial_transport_gate(unit)
    unit.lane_load_state_follows_staging=MethodType(follows,unit)
    unit._set_hub_state=MethodType(hub,unit)
    unit.system_Test=MethodType(system_test,unit)
    unit._sync_slot_states=MethodType(sync,unit)
    unit._dispatch_load_runout=MethodType(dispatch,unit)
    unit._cc1_initial_bound=True
