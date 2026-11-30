"""xdg-desktop-portal ScreenCast client (GNOME Wayland), using Gio's D-Bus.

Flow: CreateSession -> SelectSources(monitor, embedded cursor) -> Start (the
GNOME share dialog) -> OpenPipeWireRemote. The result is a PipeWire fd and the
node id of the screen stream, which GStreamer's pipewiresrc consumes.

With persist_mode=2 the portal hands back a restore token; it is saved so the
next run starts without the dialog (pass --pick-screen to choose again).
"""
import os
import secrets
from pathlib import Path

import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = 'org.freedesktop.portal.Desktop'
OBJ_PATH = '/org/freedesktop/portal/desktop'
IFACE = 'org.freedesktop.portal.ScreenCast'
REQ_IFACE = 'org.freedesktop.portal.Request'

SOURCE_MONITOR = 1
CURSOR_HIDDEN, CURSOR_EMBEDDED, CURSOR_METADATA = 1, 2, 4
PERSIST_UNTIL_REVOKED = 2

TOKEN_FILE = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local' / 'state')) / \
    'goggles-sender' / 'screencast-restore-token'


class PortalError(RuntimeError):
    pass


class ScreenCast:
    """Holds the portal session open for as long as the object lives."""

    def __init__(self, timeout_s=300):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace('.', '_')
        self.timeout_ms = int(timeout_s * 1000)
        self.session = None
        self.node_id = None
        self.size = None
        self.fd = None

    # -- helpers ---------------------------------------------------------
    def _props(self):
        v = self.bus.call_sync(BUS_NAME, OBJ_PATH, 'org.freedesktop.DBus.Properties', 'Get',
                               GLib.Variant('(ss)', (IFACE, 'AvailableCursorModes')),
                               GLib.VariantType('(v)'), Gio.DBusCallFlags.NONE, -1, None)
        return v.unpack()[0]

    def _request(self, method, args_fmt, args, options):
        """Call a portal method that answers through a Request object's Response signal."""
        token = 'gs_' + secrets.token_hex(6)
        options = dict(options)
        options['handle_token'] = GLib.Variant('s', token)
        req_path = '/org/freedesktop/portal/desktop/request/%s/%s' % (self.sender, token)
        loop = GLib.MainLoop()
        answer = {}

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            answer['code'], answer['results'] = code, results
            loop.quit()

        sub = self.bus.signal_subscribe(BUS_NAME, REQ_IFACE, 'Response', req_path, None,
                                        Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
        # NO_MATCH_RULE needs an explicit match rule so the bus routes the signal to us
        rule = "type='signal',interface='%s',member='Response',path='%s'" % (REQ_IFACE, req_path)
        self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                           'AddMatch', GLib.Variant('(s)', (rule,)), None, Gio.DBusCallFlags.NONE, -1, None)
        try:
            variant_args = GLib.Variant('(%sa{sv})' % args_fmt, tuple(args) + (options,))
            self.bus.call_sync(BUS_NAME, OBJ_PATH, IFACE, method, variant_args, GLib.VariantType('(o)'),
                               Gio.DBusCallFlags.NONE, -1, None)
            timer = GLib.timeout_add(self.timeout_ms, loop.quit)
            loop.run()
            if 'code' not in answer:
                raise PortalError('%s: no answer from the portal within %d s' % (method, self.timeout_ms // 1000))
            GLib.source_remove(timer)
        finally:
            self.bus.signal_unsubscribe(sub)
        if answer['code'] == 1:
            raise PortalError('%s: screen sharing was cancelled' % method)
        if answer['code'] != 0:
            raise PortalError('%s: portal error (response %d)' % (method, answer['code']))
        return answer['results']

    # -- public ----------------------------------------------------------
    def open(self, pick_screen=False, cursor=True):
        restore = None
        if not pick_screen and TOKEN_FILE.is_file():
            restore = TOKEN_FILE.read_text().strip() or None

        res = self._request('CreateSession', '', (), {
            'session_handle_token': GLib.Variant('s', 'gs_' + secrets.token_hex(6))})
        self.session = res['session_handle']

        modes = self._props()
        if cursor and modes & CURSOR_EMBEDDED:
            cursor_mode = CURSOR_EMBEDDED
        else:
            cursor_mode = CURSOR_HIDDEN
        sel = {
            'types': GLib.Variant('u', SOURCE_MONITOR),
            'multiple': GLib.Variant('b', False),
            'cursor_mode': GLib.Variant('u', cursor_mode),
            'persist_mode': GLib.Variant('u', PERSIST_UNTIL_REVOKED),
        }
        if restore:
            sel['restore_token'] = GLib.Variant('s', restore)
        self._request('SelectSources', 'o', (self.session,), sel)

        res = self._request('Start', 'os', (self.session, ''), {})
        streams = res.get('streams') or []
        if not streams:
            raise PortalError('Start: the portal returned no stream')
        self.node_id, props = streams[0]
        self.size = tuple(props.get('size', (0, 0)))
        if res.get('restore_token'):
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(res['restore_token'])

        reply, fdlist = self.bus.call_with_unix_fd_list_sync(
            BUS_NAME, OBJ_PATH, IFACE, 'OpenPipeWireRemote',
            GLib.Variant('(oa{sv})', (self.session, {})), GLib.VariantType('(h)'),
            Gio.DBusCallFlags.NONE, -1, None, None)
        self.fd = fdlist.get(reply.unpack()[0])
        return self.fd, self.node_id

    def close(self):
        if self.session:
            try:
                self.bus.call_sync(BUS_NAME, self.session, 'org.freedesktop.portal.Session', 'Close',
                                   None, None, Gio.DBusCallFlags.NONE, -1, None)
            except GLib.Error:
                pass
            self.session = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
