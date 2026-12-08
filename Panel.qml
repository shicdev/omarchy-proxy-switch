import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "shicdev.proxy-switch"
  ipcTarget: "shicdev.proxy-switch"

  property string fixedEdge: "center"
  readonly property bool vertical: bar ? bar.vertical : false
  readonly property int barSize: bar ? bar.barSize : (vertical ? Style.bar.sizeVertical : Style.bar.sizeHorizontal)

  implicitWidth: root.vertical ? root.barSize : button.implicitWidth
  implicitHeight: root.vertical ? button.implicitHeight : root.barSize

  readonly property string homeDir: Quickshell.env("HOME")
  readonly property string configDir: Quickshell.env("XDG_CONFIG_HOME") || (homeDir + "/.config")
  readonly property string stateDir: Quickshell.env("XDG_STATE_HOME") || (homeDir + "/.local/state")
  readonly property string pluginDir: {
    var u = String(Qt.resolvedUrl("."))
    if (u.indexOf("file://") === 0) u = decodeURIComponent(u.slice(7))
    return u.replace(/\/+$/, "")
  }
  readonly property string scriptPath: pluginDir + "/proxy.py"

  property bool isProxyOn: false
  property bool isBusy: false
  // Optimistic target while proxy.sh on/off is in flight (-1 = none, 0 = off, 1 = on)
  property int proxyTarget: -1
  readonly property bool proxyOn: proxyTarget === 1 ? true : (proxyTarget === 0 ? false : isProxyOn)
  property bool initialized: false
  property bool addressFieldFocused: false
  property string addressText: ""
  property string savedAddress: ""
  property string actionErrorKey: ""
  property string ipState: "idle"
  property string ipValue: ""
  property int ipRequestSeq: 0
  property bool ipPendingRefresh: false

  readonly property var parsedAddress: parseProxyAddress(root.addressText)
  readonly property bool canEnableProxy: root.parsedAddress.valid
  readonly property bool isCheckingIp: root.ipState === "checking"

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.rgba(foreground.r, foreground.g, foreground.b, 0.6)

  readonly property bool hintIsError: {
    if (root.actionErrorKey !== "") return true
    return !root.isProxyOn && !root.parsedAddress.empty && !root.parsedAddress.valid
  }

  readonly property string hintText: {
    if (root.actionErrorKey !== "") return strings.t(root.actionErrorKey)
    if (root.isProxyOn) return strings.t("panel.lockedHint")
    if (root.parsedAddress.empty) return strings.t("panel.emptyHint")
    if (!root.parsedAddress.valid) return strings.t("panel.invalidHint")
    return ""
  }

  readonly property string ipDisplayText: {
    if (root.ipState === "checking") return strings.t("panel.ipChecking")
    if (root.ipState === "failed") return strings.t("panel.ipFailed")
    if (root.ipState === "ok" && root.ipValue !== "") return root.ipValue
    return strings.t("panel.ipIdle")
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  function sanitizePlainText(value, maxLen) {
    const limit = maxLen || 80
    const cleaned = String(value || "")
      .replace(/[\u0000-\u001F\u007F]+/g, " ")
      .replace(/[<>&]/g, "")
      .replace(/\s+/g, " ")
      .trim()
    return cleaned.length > limit ? cleaned.slice(0, limit - 1) + "…" : cleaned
  }

  function formatTooltip() {
    const raw = root.isProxyOn
      ? strings.t("tooltip.on").replace("%1", sanitizePlainText(root.addressText, 64))
      : (root.canEnableProxy ? strings.t("tooltip.off") : strings.t("tooltip.offEmpty"))
    const lines = raw.split("\n")
    const out = []
    for (let i = 0; i < lines.length; i++) {
      const clean = sanitizePlainText(lines[i], 120)
      if (clean.length > 0) out.push(clean)
    }
    return out.join("\n")
  }

  function parseProxyAddress(raw) {
    let text = String(raw || "").trim()
    if (text.length === 0) {
      return { valid: false, empty: true, host: "", port: 0, normalized: "" }
    }

    text = text.replace(/^(?:https?|socks5h?):\/\//i, "").replace(/\/+$/, "")
    if (text.length === 0 || text.length > 260) {
      return { valid: false, empty: false, host: "", port: 0, normalized: "" }
    }

    let host = ""
    let portStr = ""
    if (text.charAt(0) === "[") {
      const closeIdx = text.indexOf("]")
      if (closeIdx <= 1 || closeIdx + 2 > text.length || text.charAt(closeIdx + 1) !== ":") {
        return { valid: false, empty: false, host: "", port: 0, normalized: "" }
      }
      host = text.slice(0, closeIdx + 1)
      portStr = text.slice(closeIdx + 2)
      if (!/^\[[0-9A-Fa-f:]{2,45}\]$/.test(host) || host.indexOf(":") === -1) {
        return { valid: false, empty: false, host: "", port: 0, normalized: "" }
      }
    } else {
      const colonIdx = text.lastIndexOf(":")
      if (colonIdx <= 0 || text.indexOf(":") !== colonIdx) {
        return { valid: false, empty: false, host: "", port: 0, normalized: "" }
      }
      host = text.slice(0, colonIdx)
      portStr = text.slice(colonIdx + 1)
      if (
        host.length > 253 ||
        host.charAt(0) === "-" ||
        host.charAt(0) === "." ||
        host.charAt(host.length - 1) === "." ||
        host.indexOf("..") !== -1 ||
        !/^[A-Za-z0-9._-]+$/.test(host)
      ) {
        return { valid: false, empty: false, host: "", port: 0, normalized: "" }
      }
      const labels = host.split(".")
      if (/^[0-9.]+$/.test(host)) {
        if (labels.length !== 4) {
          return { valid: false, empty: false, host: "", port: 0, normalized: "" }
        }
        for (let i = 0; i < 4; i++) {
          if (!/^(?:0|[1-9][0-9]{0,2})$/.test(labels[i]) || parseInt(labels[i], 10) > 255) {
            return { valid: false, empty: false, host: "", port: 0, normalized: "" }
          }
        }
      } else {
        for (let i = 0; i < labels.length; i++) {
          if (labels[i].length > 63 || !/^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$/.test(labels[i])) {
            return { valid: false, empty: false, host: "", port: 0, normalized: "" }
          }
        }
      }
    }

    if (!/^[1-9][0-9]{0,4}$/.test(portStr)) {
      return { valid: false, empty: false, host: "", port: 0, normalized: "" }
    }
    const port = parseInt(portStr, 10)
    if (isNaN(port) || port < 1 || port > 65535) {
      return { valid: false, empty: false, host: "", port: 0, normalized: "" }
    }
    return { valid: true, empty: false, host: host, port: port, normalized: host + ":" + String(port) }
  }

  function logStderr(context, rawStderr) {
    var msg = sanitizePlainText(rawStderr, 200)
    if (msg.length > 0) {
      console.warn("[shicdev.proxy-switch] " + context + ": " + msg)
    }
  }

  function refreshState() {
    if (!stateProcess.running) stateProcess.running = true
  }

  function persistAddressDraft() {
    if (root.isProxyOn || saveProcess.running) return
    if (root.parsedAddress.empty) {
      if (root.savedAddress !== "") {
        saveProcess.command = ["python3", root.scriptPath, "clear-address"]
        saveProcess.pendingSaved = ""
        saveProcess.running = true
      }
      return
    }
    if (root.parsedAddress.valid && root.parsedAddress.normalized !== root.savedAddress) {
      saveProcess.command = ["python3", root.scriptPath, "set-address", root.parsedAddress.host, String(root.parsedAddress.port)]
      saveProcess.pendingSaved = root.parsedAddress.normalized
      saveProcess.running = true
    }
  }

  function enableProxy() {
    if (root.isBusy || root.isProxyOn || !root.canEnableProxy) return
    root.actionErrorKey = ""
    root.proxyTarget = 1
    root.isBusy = true
    actionProcess.command = ["python3", root.scriptPath, "on", root.parsedAddress.host, String(root.parsedAddress.port)]
    actionProcess.nextNormalized = root.parsedAddress.normalized
    actionProcess.running = true
  }

  function disableProxy() {
    if (root.isBusy || !root.isProxyOn) return
    root.actionErrorKey = ""
    root.proxyTarget = 0
    root.isBusy = true
    actionProcess.command = ["python3", root.scriptPath, "off"]
    actionProcess.nextNormalized = ""
    actionProcess.running = true
  }

  function toggleProxy() {
    if (root.isBusy) return
    if (root.proxyOn) {
      root.disableProxy()
    } else if (root.canEnableProxy) {
      root.enableProxy()
    } else {
      root.focusAddressField()
    }
  }

  function fetchIp(force) {
    if (ipProcess.running) {
      if (force) {
        root.ipRequestSeq += 1
        root.ipPendingRefresh = true
        root.ipState = "checking"
        root.ipValue = ""
        ipProcess.running = false
      }
      return
    }
    root.ipPendingRefresh = false
    root.ipRequestSeq += 1
    ipProcess.requestSeq = root.ipRequestSeq
    root.ipState = "checking"
    ipProcess.running = true
  }

  function openEnvEditor() {
    if (editProcess.running) return
    if (!root.isProxyOn && root.parsedAddress.valid && root.parsedAddress.normalized !== root.savedAddress) {
      editProcess.command = ["python3", root.scriptPath, "edit-config", root.parsedAddress.host, String(root.parsedAddress.port)]
      root.savedAddress = root.parsedAddress.normalized
    } else {
      editProcess.command = ["python3", root.scriptPath, "edit-config"]
    }
    editProcess.running = true
    root.close()
  }

  function focusAddressField() {
    if (panel.loadedContent && panel.loadedContent.addressField && !root.isProxyOn) {
      panel.loadedContent.addressField.forceActiveFocus()
    }
  }

  onOpenedChanged: {
    if (opened) {
      root.actionErrorKey = ""
      root.refreshState()
      if (!root.isBusy) {
        root.fetchIp(false)
      }
      if (!root.isProxyOn && !root.canEnableProxy) {
        Qt.callLater(root.focusAddressField)
      }
    } else {
      root.persistAddressDraft()
    }
  }

  // Watch state and config directories instead of polling on an idle timer.
  FileView {
    path: root.stateDir
    watchChanges: true
    printErrors: false
    onFileChanged: root.refreshState()
  }

  FileView {
    path: root.stateDir + "/proxy-switch"
    watchChanges: true
    printErrors: false
    onFileChanged: root.refreshState()
  }

  FileView {
    path: root.configDir + "/proxy-switch"
    watchChanges: true
    printErrors: false
    onFileChanged: root.refreshState()
  }

  // 1. Read persisted proxy state and saved address.
  Process {
    id: stateProcess
    running: true
    command: ["python3", root.scriptPath, "state"]
    stdout: StdioCollector {
      id: stateStdout
      waitForEnd: true
    }
    stderr: StdioCollector {
      id: stateStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      root.logStderr("state", stateStderr.text)
      if (exitCode !== 0) {
        console.warn("[shicdev.proxy-switch] state probe exited with code " + exitCode)
        return
      }
      var lines = String(stateStdout.text || "").replace(/\r/g, "").split("\n")
      var isOn = (lines[0] || "").trim() === "on"
      var parsed = root.parseProxyAddress((lines[1] || "").trim())
      var addr = parsed.valid ? parsed.normalized : ""
      var stateChanged = root.initialized && (isOn !== root.isProxyOn)
      root.isProxyOn = isOn
      if (!root.isBusy) {
        root.proxyTarget = -1
      }
      root.savedAddress = addr
      if (!root.initialized || !root.addressFieldFocused || isOn) {
        root.addressText = addr
      }
      root.initialized = true
      if (stateChanged && root.opened && !root.isBusy) {
        root.fetchIp(true)
      }
    }
  }

  // 2. Persist address draft when edited while disabled.
  Process {
    id: saveProcess
    running: false
    property string pendingSaved: ""
    stderr: StdioCollector {
      id: saveStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      root.logStderr("save-address", saveStderr.text)
      if (exitCode === 0) {
        root.savedAddress = pendingSaved
      } else {
        root.actionErrorKey = "panel.saveFailed"
      }
    }
  }

  // 3. Enable or disable proxy via argv (no shell interpolation).
  Process {
    id: actionProcess
    running: false
    property string nextNormalized: ""
    stderr: StdioCollector {
      id: actionStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      root.isBusy = false
      root.logStderr("toggle", actionStderr.text)
      if (exitCode === 0) {
        root.isProxyOn = (root.proxyTarget === 1) ? true : (root.proxyTarget === 0 ? false : root.isProxyOn)
        root.actionErrorKey = ""
        if (nextNormalized !== "") {
          root.addressText = nextNormalized
          root.savedAddress = nextNormalized
        }
        root.ipState = "checking"
        root.ipValue = ""
        root.fetchIp(true)
      } else {
        root.actionErrorKey = "panel.actionFailed"
      }
      root.proxyTarget = -1
      root.refreshState()
    }
  }

  // 4. Open ~/.config/proxy-switch/env in the system default editor.
  Process {
    id: editProcess
    running: false
    stderr: StdioCollector {
      id: editStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      root.logStderr("edit-config", editStderr.text)
      if (exitCode !== 0) {
        console.warn("[shicdev.proxy-switch] edit-config exited with code " + exitCode)
      }
    }
  }

  // 5. Async exit IP lookup (triggered on panel open, proxy toggle, or Refresh button).
  // Pass --session so stale proxy env inherited by Quickshell at login is ignored.
  Process {
    id: ipProcess
    running: false
    property int requestSeq: 0
    command: ["python3", root.scriptPath, "ip", "--session"]
    stdout: StdioCollector {
      id: ipStdout
      waitForEnd: true
    }
    stderr: StdioCollector {
      id: ipStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      if (requestSeq !== root.ipRequestSeq) {
        if (root.ipPendingRefresh) {
          root.ipPendingRefresh = false
          Qt.callLater(function() { root.fetchIp(false) })
        }
        return
      }
      root.logStderr("ip", ipStderr.text)
      var clean = root.sanitizePlainText(ipStdout.text, 80)
      if (exitCode === 0 && clean.length > 0) {
        root.ipValue = clean
        root.ipState = "ok"
      } else {
        root.ipValue = ""
        root.ipState = "failed"
      }
    }
  }

  // Bar icon button: left-click opens panel, right/middle-click toggles when address is valid.
  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󱘖"
    useActiveColor: true
    active: root.proxyOn
    activeColor: Commons.Color.accent
    tooltipText: root.formatTooltip()

    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton || mouseButton === Qt.MiddleButton) {
        if (root.isProxyOn) {
          root.disableProxy()
        } else if (root.canEnableProxy) {
          root.enableProxy()
        } else {
          if (!root.opened) root.open()
          Qt.callLater(root.focusAddressField)
        }
      } else {
        root.toggle()
      }
    }
  }

  // Popout panel
  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(340))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      id: keyCatcher
      property alias addressField: addressField
      anchors.fill: parent
      implicitHeight: contentColumn.implicitHeight
      blocked: addressField.activeFocus
      onCloseRequested: root.close()

      Column {
        id: contentColumn
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: Style.space(12)

        PanelHero {
          foreground: root.foreground
          title: strings.t("panel.title")
          meta: root.proxyOn ? strings.t("panel.statusOn") : strings.t("panel.statusOff")
          iconOpacity: root.proxyOn ? 1.0 : 0.55
          iconComponent: Component {
            Text {
              textFormat: Text.PlainText
              text: "󱘖"
              font.family: Style.font.family
              font.pixelSize: Style.font.display
              color: root.proxyOn ? Commons.Color.accent : root.foreground
            }
          }
          trailingControl: Component {
            ToggleSwitch {
              checked: root.proxyOn
              busy: root.isBusy
              opacity: (root.proxyOn || root.canEnableProxy) ? 1.0 : 0.45
              foreground: root.foreground
              accent: Commons.Color.accent
              onToggled: root.toggleProxy()
            }
          }
        }

        PanelSeparator {
          foreground: root.foreground
        }

        // Proxy address input (disabled while proxy is active; required to enable)
        Column {
          width: parent.width
          spacing: Style.space(6)

          Text {
            textFormat: Text.PlainText
            text: strings.t("panel.addressLabel")
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            color: root.dim
          }

          TextField {
            id: addressField
            width: parent.width
            foreground: root.foreground
            accent: Commons.Color.accent
            placeholderText: strings.t("panel.addressPlaceholder")
            enabled: !root.isProxyOn && !root.isBusy
            opacity: enabled ? 1.0 : 0.55

            Behavior on opacity {
              NumberAnimation {
                duration: Style.duration(150)
                easing.type: Easing.OutCubic
              }
            }

            Component.onCompleted: text = root.addressText

            Connections {
              target: root
              function onAddressTextChanged() {
                if (addressField.text !== root.addressText) {
                  addressField.text = root.addressText
                }
              }
              function onIsProxyOnChanged() {
                if (root.isProxyOn && addressField.activeFocus) {
                  keyCatcher.forceActiveFocus()
                }
              }
            }

            onTextEdited: {
              root.actionErrorKey = ""
              root.addressText = text
            }

            onActiveFocusChanged: {
              root.addressFieldFocused = activeFocus
              if (!activeFocus) {
                root.persistAddressDraft()
              }
            }

            onAccepted: {
              if (!root.isProxyOn && root.canEnableProxy) {
                root.enableProxy()
              }
            }

            Keys.onEscapePressed: root.close()
          }

          Text {
            textFormat: Text.PlainText
            visible: root.hintText !== ""
            width: parent.width
            elide: Text.ElideRight
            text: root.hintText
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            color: root.hintIsError ? Commons.Color.urgent : root.dim
          }
        }

        // Exit IP row
        RowLayout {
          width: parent.width
          spacing: Style.space(8)

          Text {
            textFormat: Text.PlainText
            text: strings.t("panel.exitIpLabel")
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            color: root.dim
          }

          Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            elide: Text.ElideRight
            text: root.ipDisplayText
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            color: root.ipState === "ok"
              ? Commons.Color.accent
              : (root.ipState === "failed" ? Commons.Color.urgent : root.foreground)
          }
        }

        PanelSeparator {
          foreground: root.foreground
        }

        // Action buttons
        RowLayout {
          width: parent.width
          spacing: Style.space(8)

          Button {
            Layout.fillWidth: true
            text: root.isCheckingIp ? strings.t("panel.checkingIp") : strings.t("panel.refreshIp")
            iconText: "󰑐"
            bordered: true
            enabled: !root.isCheckingIp
            onClicked: root.fetchIp()
          }

          Button {
            text: strings.t("panel.editEnv")
            iconText: "󰏫"
            tooltipText: strings.t("panel.editEnvTooltip")
            bordered: true
            foreground: root.foreground
            onClicked: root.openEnvEditor()
          }
        }
      }
    }
  }
}
