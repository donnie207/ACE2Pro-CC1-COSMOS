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

VERSION = '2.9.0'
ACE2_MAX_SPEED = 100.0
ACE2_SPEED_KEYS = ('max_feed_speed', 'feed_speed', 'retract_speed', 'load_approach_speed')
INITIAL_APPROACH_CLEARANCE = 50
INITIAL_MIN_DISTANCE = 100
INITIAL_MOTOR_TOLERANCE = 10
INITIAL_CORRECTION_MAX = 300
FEED_INFO_KEY = 'cc1_signed_feed_info'
SENSOR_MASK_KEY = 'cc1_verified_sensor_mask'
EJECT_STATUS_KEY = 'cc1_explicit_eject_status'
EJECT_LIVE_KEY = 'cc1_verified_eject_live_status'
INITIAL_STATUS_KEY = 'cc1_explicit_initial_status'
INITIAL_IDLE_KEY = 'cc1_initial_idle'
INITIAL_DIAG_KEY = 'cc1_initial_validation'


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
        if state not in (0, 1, 2, 3) or filament not in (0, 1, 2):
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
                # Explicit nonzero IDLE is mandatory. READY/EMPTY and no-assist
                # are legal omitted proto3 scalars, never missing slot records.
                if work == 1 and assist == 0 and all(state == 0 for state in states):
                    result['result'][EJECT_STATUS_KEY] = True
                if assist == 0 and all(state in (0, 2) for state in states):
                    result['result'][EJECT_LIVE_KEY] = True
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
                                 hub_reserve=hub.hub_clear_move_dis))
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
                                             for n,l in unit.lanes.items()), park)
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
        require(cold_heater is None, 'infinite spool requires heated unload')
        require(all(type(v) in (bool, int) and v in (0, 1) for v in (h, t)),
                f'unknown runout sensor state: hub={h!r}, toolhead={t!r}')
    else:
        require(h, f'hub sensor not occupied (hub={h!r}, toolhead={t!r}, runout=False)')
        require(t, f'toolhead sensor not occupied (hub={h!r}, toolhead={t!r}, runout=False)')
    require(math.isfinite(speed) and 5 <= speed <= _sync_unload_speed_max(unit) and speed == int(speed), f'unsupported tool unload speed {speed!r}')
    require(lane.extruder_obj is extruder and extruder.lane_loaded == lane.name,
            f'toolhead ownership mismatch: lane_loaded={extruder.lane_loaded!r}')
    # Native set_unloaded() can clear the lane flag without clearing the
    # extruder's actual ownership. Only a verified native rollover permits it.
    require(lane.tool_loaded or (runout and _native_infinite_rollover(unit, lane)),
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


def _status_read(unit, ace, guard, *, encoder=False):
    """Native two-second read timeout; tolerate transient lost read replies.

    For stationary boundaries only. Never retry a motor command or use a
    cached status as proof of readiness. A real error is not a timeout.
    """
    from extras.AFC_ACE2 import ACETimeoutError
    reactor = unit.afc.reactor
    for attempt in range(3):
        guard()
        try:
            status = (ace.send_command('get_feed_info', timeout=2.) if encoder else
                      ace.get_status(timeout=2.))
        except ACETimeoutError:
            guard()
            if attempt == 2:
                raise
            reactor.pause(reactor.monotonic() + .5)
        else:
            guard()
            return status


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
    runout = not park_only and _native_infinite_rollover(unit, lane)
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
        result = ace.send_command('get_feed_info', timeout=2.)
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
        raise ValueError('ACE2 STOP not confirmed; inspect path manually')

    def stopped_values(requested, encoder_extra=2, *, encoder_limit=None, handoff=False):
        from extras.AFC_ACE2 import ACETimeoutError
        last = None
        peak_m = peak_e = 0
        for _ in range(5):
            pause(.1)
            if not park_only:
                if state(stopped=True) != 'ready':
                    stop()
                    raise ValueError('encoder measurement requires stopped motor')
                if handoff and (tool() or not hub.state):
                    raise ValueError('handoff measurement requires clear tool and occupied hub')
            try:
                sample = row()
            except ACETimeoutError:
                if park_only:
                    raise  # calibration behavior unchanged
                # Retry only a read, not a movement, after verifying idle again.
                last = None
                continue
            m, e = values(sample, requested, encoder_extra, encoder_limit=encoder_limit)
            idle = state(stopped=True) == 'ready'
            if not park_only and not idle:
                stop()
                raise ValueError('motor changed state during stopped encoder measurement')
            if handoff:
                if tool() or not hub.state or m <= 0 or e <= 0 or abs(m-e) > 5:
                    raise ValueError('invalid stopped handoff sensor, progress or slip')
                if m < peak_m-1 or e < peak_e-1:
                    raise ValueError('stopped handoff counter regression')
                peak_m, peak_e = max(peak_m,m), max(peak_e,e)
            if idle and m > 0 and sample == last:
                return (peak_m,peak_e) if handoff else (m,e)
            last = sample
        raise ValueError('no stable stopped encoder measurement of confirmed motion')

    try:
        encoder_used = motor_used = 0
        handoff_required = not park_only
        if not park_only:
            afc.toolhead.wait_moves()
            unit._stop_feed_assist(slot)
            if unit._feed_assist_active or unit._rollback_assist_active:
                raise ValueError('ACE2 assist stop not confirmed')
            # Re-read physical switches AFTER the native quick pull/cut/tip
            # phase and after stopping rollback assist, not from stale status.
            if runout:
                if state(stopped=True) != 'ready':
                    raise ValueError('infinite spool: ACE not idle after rollback assist')
                h, t = hub.state, tool()
                if any(type(v) not in (bool, int) or v not in (0, 1) for v in (h, t)):
                    raise ValueError(f'infinite spool: unknown sensor state hub={h!r}, toolhead={t!r}')
                unit.logger.info(f'CC1 infinite spool {lane.name}: after assist hub={bool(h)} toolhead={bool(t)} slot_present={slot_present}')
                # A continuous path cannot have filament at the downstream
                # switch but none at the upstream switch. Do not fast-pull
                # potentially disconnected material or mark it cleared.
                if t and not h:
                    raise ValueError('infinite spool: hub clear but toolhead occupied after rollback assist; inspect continuous path')
                handoff_required = bool(t)
                if not t:
                    lane.unsync_to_extruder(gcmd=gcmd)
        if handoff_required:
            # Sensor-referenced search, no CMD76 while either motor moves.
            requested = limit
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
            m, e = stopped_values(requested, encoder_extra=5, handoff=True)
            if tool() or not hub.state or e <= 0 or abs(m-e) > 5 or e > limit:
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
        def to_hub(distance):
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

        # For rollover only, a path already clear after the native assist
        # does not need another hub search. The native eject follows and uses
        # full-path geometry when we lack a verified park reference.
        if runout and (tool() not in (False, 0) or hub.state not in (False, True, 0, 1)):
            raise ValueError('infinite spool: sensor changed before hub return')
        hub_reference = bool(hub.state) or not runout
        cleared = to_hub(remaining) if hub_reference else True
        if not cleared:
            m, e = stopped_values(remaining, encoder_limit=encoder_remaining + 2)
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
            raise ValueError('path occupied after retract stop')
        if runout and any(type(v) not in (bool, int) or v not in (0, 1) for v in (tool(), hub.state)):
            raise ValueError('infinite spool: local sensor clearance not confirmed')
        # In a runout the next native operation is full ejection, not
        # another tool load from this lane. If no hub edge was observed or
        # the slot is still empty, don't demand a fictional park reference.
        parked = not runout or (hub_reference and slot_present)
        if parked:
            # Native wait helper for the final bounded parking movement.
            start(park, unit.retract_speed)
            if (not unit._wait_for_feed_complete(slot, park, unit.retract_speed)
                    or unit._last_move_error is not None):
                raise ValueError('native park movement failed')
            if state(stopped=True) != 'ready':
                raise ValueError('park stop not confirmed')
            moving = False
            # Encoder tolerance is the position tolerance; keep a distinct
            # mechanical slip check and the original motor command ceiling.
            tolerance = 10 if park_only else 5
            m, e = stopped_values(park, encoder_extra=tolerance)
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
    # Native Infinite Spool ejects next; do not advertise an empty slot as staged.
    lane.loaded_to_hub = (parked and slot_present) if runout else True
    unit.lane_tool_unloaded(lane, gcmd=gcmd)
    unit._hub_load_suppressed.add(lane.name)
    return True


def bind_unload_preview(unit, search_mm=100):
    """Offline tests only. Not called by the Klipper entry point."""
    if getattr(unit, '_cc1_preview_bound', False):
        raise ValueError('CC1 preview already bound')
    if unit.type != 'ACE2':
        raise ValueError('CC1 preview requires native ACE2')
    install_decoder(unit)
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
            runout = _native_infinite_rollover(self, lane)
            if runout:
                self.logger.info(f'CC1 infinite spool {lane.name}: preflight hub={getattr(lane.hub_obj, "state", None)!r} toolhead={lane.get_toolhead_pre_sensor_state()!r} tool_loaded={lane.tool_loaded!r} lane_loaded={extruder.lane_loaded!r}')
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
def _home_hub(unit, lane, overshoot):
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

    def feed(length):
        check_idle()
        if reached():
            raise ValueError('path changed before hub feed')
        ace.feed_filament(slot, length, speed)
        guard()
        sensor = SimpleNamespace(get_toolhead_pre_sensor_state=reached)
        done = unit._wait_for_feed_complete(slot, length, speed, sensor)
        guard()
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
        if first is not None and first == second:
            try:
                m, e = abs(first['length']), first['decoder']
                # The physical search envelope is independent of a correction motor request.
                if (math.isfinite(m) and math.isfinite(e) and 0 < m <= length + 10
                        and abs(m - length) <= 10 and 0 <= e <= distance + 10):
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

    def row():
        guard()
        result = _status_read(unit, ace, guard, encoder=True)
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        try:
            return result[FEED_INFO_KEY][slot]
        except (KeyError, TypeError, IndexError):
            return None

    def feed(distance, speed, encoder_limit):
        idle()
        if sensor():
            raise ValueError('toolhead sensor changed before feed')
        try:
            ace.feed_filament(slot, distance, speed)
            if not unit._wait_for_feed_complete(slot, distance, speed,
                    SimpleNamespace(get_toolhead_pre_sensor_state=sensor)):
                raise ValueError('Bowden feed not confirmed')
            if unit._last_move_error is not None:
                raise ValueError('native ACE2 feed error')
            idle()
            reached = sensor()
            first = row()
            reactor.pause(reactor.monotonic() + .1)
            second = row()
            idle()
            if sensor() != reached:
                raise ValueError('toolhead sensor changed after feed')
            sample = None
            if first is not None and first == second:
                m, e = abs(first['length']), first['decoder']
                if (math.isfinite(m) and math.isfinite(e) and
                        0 < m <= distance + 10 and 0 <= e <= encoder_limit):
                    sample = (distance, m, e)
            # A stopped positive counter is only from the acknowledged current
            # movement; an exhausted move must have plausible motor completion
            # before another command. Motor travel is a safety check only.
            if not reached and (sample is None or sample[2] <= 0 or abs(sample[1] - distance) > 10):
                raise ValueError('unconfirmed exhausted Bowden feed')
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
    delta = load_slip_distance(samples, target=target)
    if delta:
        reached, _ = feed(delta, unit.load_approach_speed, delta + 10)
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

    def guard(allow_assist=False):
        if (ace is None or serial is None or unit._ace is not ace or not ace.connected
                or ace._serial is not serial or unit.printer.is_shutdown()
                or not lane.hub_obj.state or not lane.get_toolhead_pre_sensor_state()):
            raise ValueError('gear push lost connection or filament sensor')
        if (set(unit._feed_assist_active) - ({slot} if allow_assist else set())
                or unit._rollback_assist_active):
            raise ValueError('explicit gear push requires inactive assist')

    def idle():
        guard()
        status = _status_read(unit, ace, guard)
        guard()
        slots = status.get('slots', [])
        if (len(slots) != 4 or status.get('status') != 'ready'
                or slots[slot].get('status') != 'ready'
                or any(r.get('slot_status') != 'ready' or r.get('status') not in ('ready', 'empty') for r in slots)):
            raise ValueError('ACE2 not idle or target filament absent at gear push')

    def row():
        guard()
        result = _status_read(unit, ace, guard, encoder=True)
        guard()
        _remember_encoder_sample(unit, ace, serial, result)
        return result[FEED_INFO_KEY][slot]

    guard()
    if push:
        if not unit._wait_for_ace_ready():
            raise ValueError('ACE2 not ready for gear push')
        idle()
    measured = 0
    lane.activate_toolhead_extruder()
    if push:
        guard()
        try:
            # Start ACE first, as in 2.8.27. A refused start must not queue E.
            ace.feed_filament(slot, push, rate)
            guard()
            # Native ACK first, then E without a blocking status read.
            unit.afc.move_e_pos(push, rate, 'CC1 gear push', wait_tool=True)
            guard()
            if not unit._wait_for_feed_complete(slot, push, rate) or unit._last_move_error is not None:
                raise ValueError('gear push not confirmed by native waiter')
            idle()
            first = row()
            reactor = unit.afc.reactor
            reactor.pause(reactor.monotonic() + .1)
            second = row()
            idle()
            # Encoder position is decisive after a confirmed short movement.
            # No additional ACE motion if the synchronised push is too short.
            m, measured = first['length'], first['decoder']
            if (first != second or measured <= 0 or abs(measured - push) > 1):
                raise ValueError('gear push encoder travel unconfirmed')
            if not 0 < m <= push + 1 or abs(m-measured) > 2:
                raise ValueError('gear push motor safety/slip limit')
        except Exception:
            if unit._ace is ace and ace.connected and ace._serial is serial:
                unit._stop_feed_at_sensor(slot)
            raise
    remaining = tool_stn - measured
    guard()
    assist_requested = unit._use_feed_assist(lane)
    try:
        # The finite synchronous push is finished. Native assist now supports
        # the remaining extruder travel, as in Hybrid 2.8.27.
        if assist_requested:
            unit._start_feed_assist(slot, explicit=True)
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
            _home_hub(self, lane, overshoot)
            if self._ace is not ace or not ace.connected or ace._serial is not serial:
                raise ValueError('ACE2 connection changed after hub homing')
            self._hub_load_suppressed.discard(lane.name)
            buffer_obj = lane.buffer_obj
            if buffer_obj is not None and hasattr(buffer_obj, 'enable_advance_latch'):
                buffer_obj.enable_advance_latch()
            _feed_bowden(self, lane, reserve)
            lane.loaded_to_hub = True
            self._set_hub_state(lane, True)
            slot = self._get_slot(lane.name)
            gate = getattr(self, "_cc1_preheat_gate", None)
            if gate is not None:
                gate(lane, extruder, gcmd)
            tool_stn = extruder.tool_stn or 0
            if tool_stn > 0 and not load_to_gears:
                _advance_cc1_tool_stn(self, lane, extruder, slot, tool_stn)
                self._log_delta('ACE load: tool_stn to nozzle')
            elif self._use_feed_assist(lane):
                self._start_feed_assist(slot, explicit=True)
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
                and _native_infinite_rollover(unit, runout_lane))) or afc.get_bypass_state()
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
            and _native_infinite_rollover(unit, lane)):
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

def _calibration_present_lanes(unit, ace, serial, loaded=None):
    _calibration_check_path(unit, ace, serial, loaded)
    status = ace.get_status(timeout=2.)
    _calibration_check_path(unit, ace, serial, loaded)
    slots = status.get('slots', [])
    if (len(slots) != 4 or status.get('status') != 'ready'
            or any(r.get('slot_status') != 'ready' or r.get('status') not in ('ready','empty') for r in slots)):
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
        present = _calibration_present_lanes(unit, ace, serial, loaded)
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
    for attempt in range(3):
        guard()
        try:
            result = ace.send_command('get_sensor_state', timeout=2.)
        except ACETimeoutError:
            guard()
            if attempt == 2:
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
    clear = 0
    while reactor.monotonic() < deadline:
        sample = eject_release_sample(unit, lane, ace, serial, loaded)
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
    if _native_infinite_rollover(unit, lane) and not lane.loaded_to_hub:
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
            and _native_infinite_rollover(unit, lane)):
        raise ValueError('eject requires occupied target before motion')
    if now() >= deadline:
        raise ValueError('eject time budget exhausted')
    unit._last_move_error = None
    sent = now()
    error = None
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
        except Exception as exc:
            raise ValueError('eject STOP not confirmed; inspect path manually') from exc
        if now() >= until:
            break
        count = count + 1 if _stationary_target(status, slot, unit._get_slot(loaded) if loaded is not None else None) else 0
        if count >= 2:
            break
        reactor.pause(now() + .5)
    if count < 2:
        raise ValueError('eject STOP not confirmed; inspect path manually') from error
    if error is not None:
        raise error
    # At rest only: confirm sensor state (including other loaded lane) before
    # success or the manual-removal prompt. A timeout is not a clear sensor.
    until = now() + 10.
    last = None
    count = 0
    while now() < until:
        outcome = eject_release_sample(unit, lane, ace, serial, loaded, move_start=sent)
        count = count + 1 if outcome == last and outcome in ('clear','occupied') else 1
        last = outcome
        if count >= 2 and outcome in ('clear','occupied') and now() < until:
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
    rollover = loaded is None and _native_infinite_rollover(unit, lane)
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

def initial_limit(distances, park):
    """Nominal park coordinate: configured grip-to-hub distance minus park retract.

    Use the shortest lane for the shared setting; the actual move uses its own
    lane limit. These are configured distances, not an absolute position sensor.
    """
    distances = tuple(distances)
    if (type(park) not in (int, float) or not math.isfinite(park) or not 1 <= park
            or not distances or any(type(d) not in (int, float) or not math.isfinite(d)
                                    or not INITIAL_MIN_DISTANCE + park <= d <= 10000
                                    for d in distances)):
        raise ValueError('invalid initial feed hub/park geometry')
    return math.floor(min(distances) - park)


def initial_length(unit, lane):
    n = unit.stage_initial_dist
    park = lane.hub_obj.hub_clear_move_dis
    maximum = initial_limit((lane.dist_hub,), park)
    if getattr(unit, '_cc1_auto_initial_distance', False):
        return maximum
    if (type(n) not in (int,float) or not math.isfinite(n) or int(n) != n
            or not INITIAL_MIN_DISTANCE <= n <= maximum):
        raise ValueError('initial feed requires %d–%d mm, leaving %g mm before hub (park distance)'
                         % (INITIAL_MIN_DISTANCE, maximum, park))
    return int(n)


def initial_rfid(ace, slot):
    """One optional live-read; never enable factory identify or move to find a tag."""
    try:
        data = ace.send_command('filament_identify', {'index': slot}, timeout=2.)
    except Exception:
        return None
    if (not isinstance(data, dict) or data.get('index') != slot or data.get('rfid') != 2
            or not isinstance(data.get('type'), str) or not re.fullmatch(r'[A-Za-z0-9 +_./-]{1,32}', data['type'])):
        return None
    return data


def apply_initial_rfid(lane, data):
    if not data or lane.spool_id:
        return False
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
    with operation():
        started = False
        reverse = False
        try:
            def move(request, move_speed, *, gripping=False, correcting=False, retract=False):
                nonlocal started, reverse
                guard()
                stationary()
                started = True  # even a lost ACK requires a stop, never replay
                reverse = retract
                if retract:
                    ace.unwind_filament(slot, request, move_speed)
                else:
                    ace.feed_filament(slot, request, move_speed)
                def path_changed():
                    guard()
                    return False
                if not unit._wait_for_feed_complete(slot, request, move_speed, SimpleNamespace(get_toolhead_pre_sensor_state=path_changed)) or unit._last_move_error is not None:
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
                return m, e, second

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
            # RFID is optional. Verify the motor/connection after the attempt.
            data = initial_rfid(ace, slot)
            status = stationary()
            if row() != second:
                raise ValueError('unexpected motor activity during RFID read')
            # Paired slots share one reader. A static read with its sibling
            # occupied cannot be attributed reliably; keep native/manual data.
            sibling = unit._reader_sibling_slot(slot)
            read = False
            if sibling is None or status['slots'][sibling]['status'] == 'empty':
                read = apply_initial_rfid(lane, data)
            lane._load_state = True
            if not background:
                unit.lane_loaded(lane, force=True, gcmd='sub_command')
            lane.send_lane_data()
            afc.save_vars()
            unit.logger.info('CC1 initial feed %s: target=%dmm encoder=%dmm motor=%dmm; RFID %s' % (lane.name, length, total_e, total_m, 'read' if read else 'unavailable; manual settings enabled'))
        except Exception:
            lane._load_state = False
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
                    if background:
                        unit._cc1_initial_uncertain = (ace, serial, slot)
            elif started and background:
                unit._cc1_initial_uncertain = (ace, serial, slot)
            raise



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
    sibling = unit._reader_sibling_slot(slot)
    assigned = bool(lane.spool_id is not None or lane.material or lane.color or lane.weight)
    data = None
    if assigned:
        reason = 'existing spool data preserved'
    elif sibling is not None and any(unit._get_slot(n) == sibling for n in present):
        reason = 'shared reader occupied; manual settings enabled'
    else:
        before = row()
        data = initial_rfid(ace, slot)
        stationary()
        if row() != before:
            raise ValueError('unexpected motor activity during parked RFID read')
        stationary()
        reason = 'unavailable; manual settings enabled'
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
    def row():
        data = _status_read(unit, ace, guard, encoder=True)
        rows = data.get(FEED_INFO_KEY)
        if not _valid_encoder_rows(rows):
            raise ValueError('Verified signed CMD76 encoder data required')
        _remember_encoder_sample(unit, ace, serial, data)
        return dict(rows[slot])
    def move(request, reverse, step, *, speed, stop_on_clear=False, start_hub=None):
        stationary(reverse if start_hub is None else start_hub)
        if progress:
            progress(name, step, 5)
        started = True
        try:
            if reverse:
                ace.unwind_filament(slot, request, speed)
            else:
                ace.feed_filament(slot, request, speed)
            def sensor():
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
            if (first != second or not minimum <= m <= request+10 or not minimum <= distance <= request+10
                    or reverse and not stop_on_clear and abs(distance-request) > INITIAL_MOTOR_TOLERANCE
                    or not reverse and (m <= 0 or hit and distance <= 0)):
                raise ValueError('Supply encoder movement not confirmed')
            if reverse and hit:
                raise ValueError('Hub sensor still occupied after retract')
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
            final_park, _ = move(park, True, 5, speed=retract_rate, start_hub=False)
            stationary(False)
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
                                    lane.hub_obj.hub_clear_move_dis)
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
                raise ValueError('previous initial feed stop unconfirmed; inspect and restart')
            other = unit._get_slot(afc.current) if afc.current is not None else None
            status = _initial_stop_status(unit, ace, serial)
            if not _stationary_target(status, slot, other):
                raise ValueError('previous initial feed stop unconfirmed; inspect and restart')
            unit._cc1_initial_uncertain = None

    def gate(method):
        @wraps(method)
        def native(*args, **kwargs):
            unit._cc1_native_depth += 1
            try:
                wait_initial()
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
                    if (not _encoder_connection(self, queued_ace, queued_serial)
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
