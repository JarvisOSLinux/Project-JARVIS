'use strict';

// How the page reaches JARVIS. main.js only calls invoke(command, args) and
// listen(event, callback), and sees the same commands, events and payloads
// either way:
// - in jarvis-app, Tauri carries them to the Rust side, which talks to the
//   daemon's local socket (src-tauri/src/ipc.rs);
// - opened in a browser through `jarvis web`, they ride one WebSocket to the
//   gateway, which relays the same socket protocol to the roles allowed it
//   (Project-JARVIS docs/web-gateway.md). This file is the only place the two
//   differ, and Project-JARVIS serves a pinned copy of this folder.
(function (global) {
    if (global.__TAURI__) {
        global.JarvisTransport = {
            kind: 'tauri',
            invoke: global.__TAURI__.core.invoke,
            listen: global.__TAURI__.event.listen,
            // The Rust side connects, and reconnects, by itself.
            connect() {},
            reconnect() {},
            endsSession: () => false,
        };
        return;
    }

    // Tauri command -> socket message. What belongs to the laptop itself
    // (widgets, file pickers, daemon shutdown, quitting the app, a transcript
    // saved to its disk) is absent: the page hides those controls or does
    // them its own way in a browser, and the gateway refuses them anyway. Settings,
    // providers, approve all and voice listening are the owner's; the gateway
    // refuses them to the other roles.
    const COMMANDS = {
        send_message:               (a) => ({
            type: 'message', content: a.content,
            ...(a.attachments && a.attachments.length ? { attachments: a.attachments } : {}),
        }),
        // A file's bytes, 32 KiB at a time; name and size go with seq 0 only.
        upload_chunk:               (a) => ({
            type: 'upload_chunk', upload: a.upload, seq: a.seq, data: a.data, last: a.last,
            name: a.name, size: a.size,
        }),
        // A file removed before it was sent; JARVIS drops its upload.
        upload_cancel:              (a) => ({ type: 'upload_cancel', upload: a.upload }),
        stop_stream:                ()  => ({ type: 'stop_stream' }),
        stop:                       ()  => ({ type: 'stop' }),
        stop_all:                   ()  => ({ type: 'stop_all' }),
        stop_task:                  (a) => ({ type: 'stop_task', pid: a.pid }),
        list_sessions:              ()  => ({ type: 'list_sessions' }),
        create_session:             (a) => ({ type: 'create_session', title: a.title }),
        switch_session:             (a) => ({ type: 'switch_session', id: a.id }),
        rename_session:             (a) => ({ type: 'rename_session', id: a.id, title: a.title }),
        delete_session:             (a) => ({ type: 'delete_session', id: a.id }),
        list_confirmations:         ()  => ({ type: 'list_confirmations' }),
        approve_confirmation:       (a) => ({ type: 'approve_confirmation', id: a.id }),
        // Project-JARVIS#353: approve, and allow the card's calls for the chat.
        allow_confirmation_for_chat: (a) => ({ type: 'approve_confirmation', id: a.id, for_chat: true }),
        deny_confirmation:          (a) => ({ type: 'deny_confirmation', id: a.id }),
        partial_approve_confirmation: (a) => ({
            type: 'partial_approve_confirmation', id: a.id, approved_indices: a.approvedIndices,
        }),
        list_clients:               ()  => ({ type: 'list_clients' }),
        // The host's sudo password, when JARVIS asks for it (trusted, owner).
        list_password_requests:     ()  => ({ type: 'list_password_requests' }),
        answer_password:            (a) => ({ type: 'password_response', id: a.id, password: a.password }),
        cancel_password:            (a) => ({ type: 'password_cancel', id: a.id }),
        // The daemon's health check; `get_status` below is the connection's.
        get_health:                 (a) => ({ type: 'get_status', full: !!a.full }),
        list_work:                  ()  => ({ type: 'list_work' }),
        approve_all_confirmations:  (a) => ({ type: 'approve_all_confirmations', ids: a.ids }),
        get_settings:               ()  => ({ type: 'get_settings' }),
        set_setting:                (a) => ({ type: 'set_setting', key: a.key, value: a.value }),
        list_providers:             ()  => ({ type: 'list_providers' }),
        add_provider:               (a) => ({
            type: 'add_provider', ptype: a.ptype, model: a.model, name: a.name,
            url: a.url, api_key: a.apiKey, temperature: a.temperature, vision: a.vision,
        }),
        edit_provider:              (a) => ({ type: 'edit_provider', name: a.name, fields: a.fields }),
        remove_provider:            (a) => ({ type: 'remove_provider', name: a.name }),
        move_provider:              (a) => ({ type: 'move_provider', name: a.name, position: a.position }),
        // The laptop's wake-word listener, as the app's mic button toggles it.
        toggle_listening:           ()  => ({ type: state === 'listening' ? 'stop_listening' : 'start_listening' }),
    };

    // Answered here, as the Tauri side answers them from the app's own state.
    const LOCAL = {
        get_status:                  () => ({ connected: connected(), state }),
        get_connection_info:         () => location.host,
        get_quit_on_daemon_shutdown: () => false,
        list_widgets:                () => [],
    };

    const listeners = {};
    let socket = null;
    let retryMs = 1000;
    let keepalive = null;
    let closedByGateway = false;
    let state = 'offline';

    function emit(event, payload) {
        (listeners[event] || []).forEach((cb) => cb({ payload }));
    }

    async function listen(event, callback) {
        (listeners[event] = listeners[event] || []).push(callback);
    }

    function connected() {
        return !!socket && socket.readyState === WebSocket.OPEN;
    }

    async function invoke(command, args) {
        if (LOCAL[command]) return LOCAL[command]();
        const build = COMMANDS[command];
        if (!build) throw new Error('Not available in the browser: ' + command);
        if (connected()) socket.send(JSON.stringify(build(args || {})));
    }

    // Socket message -> the event and payload the Tauri side emits for it.
    function route(msg) {
        switch (msg.type) {
        case 'state':
            state = msg.state;
            return emit('ipc-state', msg.state);
        case 'response':
            return emit('ipc-chunk', {
                content: msg.content, done: msg.done, comment: !!msg.comment, command: !!msg.command,
            });
        case 'upload_done':          return emit('ipc-upload-done', msg);
        case 'upload_error':         return emit('ipc-upload-error', msg);
        case 'activity':             return emit('ipc-activity', msg.text || '');
        case 'action':               return emit('ipc-action', msg);
        case 'user_message':         return emit('ipc-user-message', msg);
        case 'status':               return emit('ipc-health', msg.sections || []);
        case 'work':                 return emit('ipc-work', msg.work || {});
        case 'ack':                  return emit('ipc-ack', { message: msg.message || '', for: msg.for || null });
        case 'confirmation_request': return emit('ipc-confirm', msg);
        case 'confirmation_list':    return emit('ipc-confirmation-list', msg.confirmations || []);
        case 'session_list':         return emit('ipc-session-list', msg.sessions || []);
        case 'session_switched':     return emit('ipc-session-switched', { session: msg.session, messages: msg.messages || [] });
        case 'session_error':        return emit('ipc-session-error', msg.message);
        case 'client_list':          return emit('ipc-client-list', msg.clients || []);
        case 'password_request':     return emit('ipc-password-request', msg);
        case 'password_request_done': return emit('ipc-password-done', msg);
        case 'settings':             return emit('ipc-settings', msg.settings || []);
        case 'config_updated':       return emit('ipc-config-updated', { key: msg.key, value: msg.value });
        case 'config_error':         return emit('ipc-config-error', { key: msg.key, message: msg.message || '' });
        case 'provider_list':        return emit('ipc-provider-list', msg.providers || []);
        case 'provider_error':       return emit('ipc-provider-error', msg.message || '');
        case 'error':                return emit('ipc-error', msg.message);
        case 'gateway':              return emit('ipc-gateway', msg);
        case 'DAEMON_SHUTDOWN':      return emit('ipc-daemon-shutdown', msg);
        default:                     return undefined; // the protocol grows
        }
    }

    // 4000-range codes are the gateway ending the session on purpose (refused,
    // idle timeout, unsafe settings), where connecting again is refused again.
    // 4010 is JARVIS itself away, as it is while it restarts: a page that
    // stopped there stayed "Offline" until reloaded (2026-12-30).
    const UPSTREAM_GONE = 4010;
    function endsSession(code) {
        return code >= 4000 && code < 5000 && code !== UPSTREAM_GONE;
    }

    function connect() {
        const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
        socket = new WebSocket(`${scheme}//${location.host}/ws`);
        socket.addEventListener('open', () => {
            retryMs = 1000;
            closedByGateway = false;
            emit('ipc-connected');
            keepalive = setInterval(() => {
                if (connected()) socket.send('{"type":"ping"}');
            }, 25000);
        });
        socket.addEventListener('message', (e) => {
            try { route(JSON.parse(e.data)); } catch (_) { /* ignore a malformed frame */ }
        });
        socket.addEventListener('close', (e) => {
            clearInterval(keepalive);
            state = 'offline';
            emit('ipc-disconnected', { code: e.code, reason: e.reason });
            if (endsSession(e.code)) { closedByGateway = true; return; }
            setTimeout(connect, retryMs);
            retryMs = Math.min(retryMs * 2, 15000);
        });
    }

    global.JarvisTransport = {
        kind: 'web',
        invoke,
        listen,
        connect,
        reconnect: () => { if (closedByGateway) connect(); },
        endsSession,
    };
})(window);
