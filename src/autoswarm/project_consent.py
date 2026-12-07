"""One-use approval on the user's desktop for project conversation actions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .records import SwarmError


_ACTIONS = {
    "list_projects": "List conversation projects?",
    "find": "Find conversations in this project?",
    "create_project": "Create this project?",
    "create_thread": "Create a conversation in this project?",
    "continue_thread": "Continue this conversation?",
    "withdraw_handoff": "Withdraw this waiting handoff?",
    "begin_topic": "Use this conversation to start a project topic?",
    "link_topic": "Link this existing conversation to the topic?",
    "create_topic_thread": "Create a conversation for this topic and send its first message?",
    "send_topic": "Send this message to the conversation linked to this topic?",
}

# User-controlled fields travel as data over standard input, never as script source.
_DIALOG = r"""
ObjC.import("AppKit");
function run() {
    const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const data = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(input, $.NSUTF8StringEncoding)));
    const app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    const alert = $.NSAlert.alloc.init;
    alert.messageText = data.heading;
    alert.informativeText = "AutoSwarm requests permission for this operation only. Review the details below.";
    const scroll = $.NSScrollView.alloc.initWithFrame($.NSMakeRect(0, 0, 520, 230));
    scroll.hasVerticalScroller = true;
    scroll.borderType = $.NSBezelBorder;
    const size = scroll.contentSize;
    const text = $.NSTextView.alloc.initWithFrame($.NSMakeRect(0, 0, size.width, size.height));
    text.editable = false;
    text.selectable = true;
    text.verticallyResizable = true;
    text.horizontallyResizable = false;
    text.autoresizingMask = $.NSViewWidthSizable;
    text.maxSize = $.NSMakeSize(10000000, 10000000);
    text.textContainer.containerSize = $.NSMakeSize(size.width, 10000000);
    text.textContainer.widthTracksTextView = true;
    text.string = data.details;
    scroll.documentView = text;
    alert.accessoryView = scroll;
    const cancel = alert.addButtonWithTitle("Cancel");
    const allow = alert.addButtonWithTitle("Allow Once");
    cancel.keyEquivalent = "\r";
    allow.keyEquivalent = "";
    alert.window.defaultButtonCell = cancel.cell;
    app.activateIgnoringOtherApps(true);
    return Number(alert.runModal) === 1001 ? "allowed" : "denied";
}
"""


_WINDOWS_DIALOG = r"""
$ErrorActionPreference = 'Stop'
if (-not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) { exit 2 }
Add-Type -AssemblyName System.Windows.Forms
$data = ConvertFrom-Json ([Console]::In.ReadToEnd())
$form = New-Object Windows.Forms.Form
$form.Text = 'AutoSwarm - ' + $data.heading
$form.Width = 680
$form.Height = 460
$form.StartPosition = 'CenterScreen'
$box = New-Object Windows.Forms.RichTextBox
$box.Dock = 'Fill'
$box.ReadOnly = $true
$box.DetectUrls = $false
$box.Text = $data.details
$buttons = New-Object Windows.Forms.FlowLayoutPanel
$buttons.Dock = 'Bottom'
$buttons.Height = 42
$buttons.FlowDirection = 'RightToLeft'
$cancel = New-Object Windows.Forms.Button
$cancel.Text = 'Cancel'
$cancel.DialogResult = 'Cancel'
$allow = New-Object Windows.Forms.Button
$allow.Text = 'Allow Once'
$allow.AutoSize = $true
$allow.DialogResult = 'OK'
$buttons.Controls.Add($cancel)
$buttons.Controls.Add($allow)
$form.Controls.Add($box)
$form.Controls.Add($buttons)
$form.CancelButton = $cancel
$form.AcceptButton = $cancel
$form.ActiveControl = $cancel
try {
    if ($form.ShowDialog() -eq [Windows.Forms.DialogResult]::OK) { 'allowed' } else { 'denied' }
} finally { $form.Dispose() }
"""


def _windows_powershell() -> str:
    # Resolve the OS installation independently of PATH and caller-supplied system roots.
    import ctypes
    directory = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < length < len(directory):
        raise OSError("Could not locate the Windows system directory")
    return str(Path(directory.value) / "WindowsPowerShell/v1.0/powershell.exe")


def _decision(heading: str, details: str) -> str:
    if sys.platform == "linux":
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise SwarmError("consent_unavailable", "Project approval requires an active graphical session.")
        # Pass the desktop connection and locale, without Zenity's customizable
        # exit statuses or caller-provided GTK modules.
        desktop = {"HOME", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG"}
        env = {key: value for key, value in os.environ.items() if key in desktop or key.startswith("LC_")}
        env["PATH"] = os.defpath
        result = subprocess.run(
            ["/usr/bin/zenity", "--text-info", "--title=AutoSwarm - " + heading,
             "--width=680", "--height=460", "--checkbox=I approve this operation",
             "--ok-label=Allow Once", "--cancel-label=Cancel"],
            input=details, env=env, capture_output=True, encoding="utf-8", timeout=120,
        )
        if result.returncode == 0 and result.stdout == "":
            return "allowed"
        if result.returncode == 1 and not result.stderr:
            return "denied"
        return "unavailable"
    options = {}
    if sys.platform == "win32":
        powershell = _windows_powershell()
        command = [powershell, "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS_DIALOG]
        # Load the built-in PowerShell cmdlets from the OS installation.
        env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
        env["PSModulePath"] = str(Path(powershell).parent / "Modules")
        options["env"] = env
    elif sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-l", "JavaScript", "-e", _DIALOG]
    else:
        raise SwarmError("consent_unavailable", "No project approval dialog is available on this platform.")
    result = subprocess.run(command, input=json.dumps({"heading": heading, "details": details}),
                            capture_output=True, encoding="utf-8", timeout=120, **options)
    if result.returncode == 0 and result.stdout in ("allowed\n", "denied\n"):
        return result.stdout.rstrip("\n")
    return "unavailable"


def confirm(
    action: str, *, project: str | Path | list[str | Path] | tuple[str | Path, ...], provider: str | None = None,
    title: str | None = None, thread_id: str | None = None,
    prompt: str | None = None, parent: str | Path | None = None, roots: tuple[str, ...] = (), project_id: str | None = None,
    topic_id: str | None = None, conversation_title: str | None = None,
    source_provider: str | None = None, source_thread_id: str | None = None,
    destination: str | None = None, writer: str | None = None, receipt_id: str | None = None,
) -> None:
    """Return only after the user explicitly chooses Allow Once for these details."""
    if action not in _ACTIONS or (not project and not (action == "list_projects" and roots)):
        raise SwarmError("consent_unavailable", "Cannot request approval without a known action and project.")
    if isinstance(project, (list, tuple)):
        if action != "list_projects":
            raise SwarmError("consent_unavailable", "This operation requires exactly one project.")
        fields = [("Project", directory) for directory in project]
    else:
        fields = [("Project", project)]
    fields.extend(("List direct child directories of", root) for root in roots)
    fields.extend([("Parent directory", parent), ("Provider", provider),
                   ("Codex project ID", project_id), ("Topic" if "topic" in action else "Title", title),
                   ("Topic ID", topic_id), ("Conversation ID", thread_id), ("Conversation title", conversation_title),
                   ("From provider", source_provider), ("From conversation", source_thread_id),
                   ("Destination", destination), ("Current writer", writer), ("Receipt ID", receipt_id)])
    # Quoting keeps newlines in titles and paths from being mistaken for other fields.
    details = "\n".join(f"{label}: {json.dumps(str(value), ensure_ascii=False)}"
                        for label, value in fields if value is not None)
    if prompt is not None:
        details += "\n\nMessage to send:\n" + prompt
    if "\0" in details:
        raise SwarmError("consent_unavailable", "The approval dialog cannot display a message containing a null character.")
    try:
        heading = _ACTIONS[action]
        if action == "create_project" and provider and provider != "codex":
            heading = "Create this local project folder?"
        decision = _decision(heading, details)
    except subprocess.TimeoutExpired:
        raise SwarmError("consent_denied", "The approval request expired.") from None
    except (OSError, UnicodeError):
        raise SwarmError("consent_unavailable", "Could not show the project approval dialog.") from None
    if decision == "allowed":
        return
    if decision == "denied":
        raise SwarmError("consent_denied", "The user declined the project operation.")
    raise SwarmError("consent_unavailable", "The project approval dialog did not return a decision.")
