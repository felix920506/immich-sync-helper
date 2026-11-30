"""Tiny AppKit calls via ctypes, so the app needs no PyObjC dependency."""

from __future__ import annotations

import sys

NS_APPLICATION_ACTIVATION_POLICY_ACCESSORY = 1


def _send():  # noqa: ANN202
    import ctypes
    import ctypes.util

    objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    # objc_msgSend must be called through a prototype matching each message
    # (it is not variadic on arm64).
    pointer = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    send_id = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(pointer)
    send_long = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(pointer)
    send_bool = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(pointer)
    app = send_id(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
    return app, objc.sel_registerName, send_long, send_bool


def _messenger():  # noqa: ANN202
    import ctypes
    import ctypes.util

    objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
    pointer = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    return objc, pointer


def hide_dock_icon() -> None:
    """Make this process menu-bar only: `[NSApp setActivationPolicy:Accessory]`."""
    if sys.platform != "darwin":
        return
    try:
        app, sel, send_long, _ = _send()
        send_long(app, sel(b"setActivationPolicy:"), NS_APPLICATION_ACTIVATION_POLICY_ACCESSORY)
    except Exception:  # noqa: BLE001 - cosmetic; a Dock icon is not fatal
        pass


def activate_app() -> None:
    """Bring this app in front of others.

    macOS 14 made activation cooperative: `[NSApp activate]` succeeds when the
    frontmost app yielded to us (see `yield_activation_to`). Older systems
    only have `activateIgnoringOtherApps:`.
    """
    if sys.platform != "darwin":
        return
    try:
        import ctypes

        app, sel, _, send_bool = _send()
        _, pointer = _messenger()
        responds = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(pointer)
        if responds(app, sel(b"respondsToSelector:"), sel(b"activate")):
            ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(pointer)(app, sel(b"activate"))
        else:
            send_bool(app, sel(b"activateIgnoringOtherApps:"), True)
    except Exception:  # noqa: BLE001 - worst case the window is raised but not focused
        pass


def yield_activation_to(pid: int) -> None:
    """Let process `pid` take focus from us (macOS 14+ cooperative activation).

    `[NSApp yieldActivationToApplication:[NSRunningApplication
    runningApplicationWithProcessIdentifier:pid]]`; a no-op on older systems.
    """
    if sys.platform != "darwin":
        return
    try:
        import ctypes

        app, sel, _, _ = _send()
        objc, pointer = _messenger()
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        responds = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(pointer)
        if not responds(app, sel(b"respondsToSelector:"), sel(b"yieldActivationToApplication:")):
            return
        by_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(pointer)
        target = by_pid(
            objc.objc_getClass(b"NSRunningApplication"),
            sel(b"runningApplicationWithProcessIdentifier:"),
            pid,
        )
        if target:
            send_obj = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(pointer)
            send_obj(app, sel(b"yieldActivationToApplication:"), target)
    except Exception:  # noqa: BLE001 - best effort
        pass
