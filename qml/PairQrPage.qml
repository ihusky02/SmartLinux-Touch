import QtQuick 2.12
import QtQuick.Layouts 1.12
import Lomiri.Components 1.3
import "ApiClient.js" as Api

Page {
    id: qrPage
    property var rootRef: null
    property bool cameraActive: false
    property string cameraStatusText: "Inicjalizacja skanera kamery..."
    property string previewInfo: ""
    property bool pairingBusy: false
    property bool scanInFlight: false
    property bool autoScanEnabled: true
    property bool torchOn: false
    property int focusModeIndex: 0 // 0=Continuous, 1=Macro, 2=Auto
    property var cameraObject: null
    property var videoOutputObject: null
    property real tapFocusX: -1
    property real tapFocusY: -1

    header: PageHeader {
        id: qrHeader
        title: "Parowanie kodem QR"
    }

    Component.onCompleted: initCameraScanner()
    Component.onDestruction: stopCameraScanner()

    function focusModeLabel() {
        if (focusModeIndex === 1) return "AF: Makro";
        if (focusModeIndex === 2) return "AF: Auto";
        return "AF: Ciągły";
    }

    function applyBestViewfinderResolution(cam) {
        try {
            if (!cam || !cam.supportedViewfinderResolutions) return;
            var list = cam.supportedViewfinderResolutions();
            if (!list || list.length === 0) return;
            var best = null;
            var bestScore = 1e12;
            for (var i = 0; i < list.length; i++) {
                var r = list[i];
                if (r.width >= 640 && r.width <= 1920) {
                    var diff = Math.abs(r.width - 1280) + Math.abs(r.height - 720);
                    if (diff < bestScore) {
                        bestScore = diff;
                        best = r;
                    }
                }
            }
            if (best && cam.viewfinder) {
                cam.viewfinder.resolution = best;
            }
        } catch (e) {}
    }

    function applyFocusMode(modeIdx, triggerLock) {
        if (!cameraObject || !cameraObject.focus) return;
        try {
            if (cameraObject.unlock) cameraObject.unlock();
            // QtMultimedia 5.12 Camera enums: FocusAuto=2, FocusContinuous=16, FocusMacro=8 (use QML enum via helper)
            if (cameraObject.applyFocusPreset) {
                cameraObject.applyFocusPreset(modeIdx, !!triggerLock);
            }
        } catch (e) {}
    }

    function triggerAutofocus(normX, normY) {
        if (!cameraObject) return;
        try {
            if (cameraObject.triggerTapFocus) {
                cameraObject.triggerTapFocus(normX, normY);
            }
            cameraStatusText = "Ustawianie ostrości (" + focusModeLabel() + ")...";
        } catch (e) {}
    }

    function toggleTorch() {
        if (!cameraObject || !cameraObject.setTorch) return;
        torchOn = !torchOn;
        try {
            cameraObject.setTorch(torchOn);
        } catch (e) {}
    }

    function initCameraScanner() {
        try {
            var qmlStr =
                'import QtQuick 2.12; ' +
                'import QtMultimedia 5.12; ' +
                'Item { ' +
                '  anchors.fill: parent; ' +
                '  property alias cam: camera; ' +
                '  property alias vid: videoOut; ' +
                '  Camera { ' +
                '    id: camera; ' +
                '    position: Camera.BackFace; ' +
                '    captureMode: Camera.CaptureViewfinder; ' +
                '    focus { ' +
                '      focusMode: Camera.FocusContinuous; ' +
                '      focusPointMode: Camera.FocusPointCenter; ' +
                '    } ' +
                '    exposure { exposureMode: Camera.ExposureAuto } ' +
                '    function applyFocusPreset(idx, doLock) { ' +
                '      unlock(); ' +
                '      if (idx === 1 && focus.isFocusModeSupported(Camera.FocusMacro)) { ' +
                '        focus.focusMode = Camera.FocusMacro; ' +
                '      } else if (idx === 2 && focus.isFocusModeSupported(Camera.FocusAuto)) { ' +
                '        focus.focusMode = Camera.FocusAuto; ' +
                '      } else if (focus.isFocusModeSupported(Camera.FocusContinuous)) { ' +
                '        focus.focusMode = Camera.FocusContinuous; ' +
                '      } else { ' +
                '        focus.focusMode = Camera.FocusAuto; ' +
                '      } ' +
                '      focus.focusPointMode = Camera.FocusPointCenter; ' +
                '      if (doLock) searchAndLock(); ' +
                '    } ' +
                '    function triggerTapFocus(nx, ny) { ' +
                '      unlock(); ' +
                '      if (nx >= 0 && ny >= 0 && focus.isFocusPointModeSupported(Camera.FocusPointCustom)) { ' +
                '        focus.focusPointMode = Camera.FocusPointCustom; ' +
                '        focus.customFocusPoint = Qt.point(nx, ny); ' +
                '      } else { ' +
                '        focus.focusPointMode = Camera.FocusPointCenter; ' +
                '      } ' +
                '      searchAndLock(); ' +
                '    } ' +
                '    function setTorch(enabled) { ' +
                '      flash.mode = enabled ? Camera.FlashVideoLight : Camera.FlashOff; ' +
                '    } ' +
                '    onCameraStatusChanged: { ' +
                '      if (cameraStatus === Camera.ActiveStatus) { ' +
                '        searchAndLock(); ' +
                '      } ' +
                '    } ' +
                '  } ' +
                '  VideoOutput { ' +
                '    id: videoOut; ' +
                '    anchors.fill: parent; ' +
                '    source: camera; ' +
                '    autoOrientation: true; ' +
                '    fillMode: VideoOutput.PreserveAspectCrop; ' +
                '  } ' +
                '}';
            var obj = Qt.createQmlObject(qmlStr, cameraContainer, "DynamicQrCamera");
            cameraObject = obj.cam;
            videoOutputObject = obj.vid;
            applyBestViewfinderResolution(cameraObject);
            cameraActive = true;
            cameraStatusText = "Auto-skan QR aktywny (libzbar). Dotknij podglądu, aby wyostrzyć.";

            // Optionally attach QZXingFilter if installed on device
            try {
                var zx = Qt.createQmlObject(
                    'import QtQuick 2.12; import QZXing 2.3; QZXingFilter { decoder { enabledDecoders: QZXing.DecoderFormat_QR_CODE } }',
                    obj,
                    "DynamicQZXing"
                );
                zx.tagFound.connect(function(tag) {
                    if (!qrPage.pairingBusy && tag && tag.indexOf("{") === 0) {
                        qrPage.autoScanEnabled = false;
                        jsonInput.text = tag;
                        submitPairing(tag);
                    }
                });
                videoOutputObject.filters = [zx];
                cameraStatusText = "Skaner QR (QZXing + libzbar) aktywny — dotknij ekranu, aby wyostrzyć.";
            } catch (zxErr) {
                // Built-in libzbar auto-scanner handles frames automatically
            }
        } catch (err) {
            cameraActive = false;
            cameraStatusText = "Aparat niedostępny w tym środowisku — użyj wklejenia JSON poniżej.";
        }
    }

    function stopCameraScanner() {
        autoScanTimer.stop();
        refocusTimer.stop();
        if (cameraObject) {
            try {
                if (torchOn && cameraObject.setTorch) cameraObject.setTorch(false);
                if (cameraObject.unlock) cameraObject.unlock();
                if (cameraObject.stop) cameraObject.stop();
            } catch (e) {}
        }
    }

    function captureFrameAndDecode(isManual) {
        if (!videoOutputObject || !videoOutputObject.grabToImage || scanInFlight || pairingBusy) {
            return;
        }
        scanInFlight = true;
        if (isManual) {
            resultLbl.text = "Dekodowanie klatki QR...";
            resultLbl.color = theme.palette.normal.baseText;
        }

        // Grab crisp 960x720 frame and save uncompressed PPM (very fast on ARM) with PNG fallback
        videoOutputObject.grabToImage(function(result) {
            if (!result) {
                qrPage.scanInFlight = false;
                return;
            }
            var targetPath = "/tmp/smartlinux_qr_capture.ppm";
            if (!result.saveToFile(targetPath)) {
                targetPath = "/tmp/smartlinux_qr_capture.png";
                if (!result.saveToFile(targetPath)) {
                    qrPage.scanInFlight = false;
                    if (isManual) {
                        resultLbl.text = "Nie udało się zapisać klatki z kamery.";
                        resultLbl.color = "#C0392B";
                    }
                    return;
                }
            }

            Api.postJson("/api/v1/local/qr/decode", { image_path: targetPath }, function(err, res) {
                qrPage.scanInFlight = false;
                if (err) {
                    if (isManual) {
                        resultLbl.text = err;
                        resultLbl.color = "#C0392B";
                    }
                    return;
                }
                if (res && res.found && res.qr_json) {
                    qrPage.autoScanEnabled = false;
                    jsonInput.text = res.qr_json;
                    cameraStatusText = "Wykryto kod QR! Trwa parowanie...";
                    submitPairing(res.qr_json);
                } else if (isManual) {
                    resultLbl.text = (res && res.message) ? res.message : "Nie rozpoznano kodu QR — dotknij podglądu, aby wyostrzyć, lub przełącz na tryb Makro.";
                    resultLbl.color = "#D35400";
                }
            });
        }, Qt.size(960, 720));
    }

    Timer {
        id: autoScanTimer
        interval: 900
        running: qrPage.cameraActive && qrPage.autoScanEnabled && !qrPage.pairingBusy
        repeat: true
        onTriggered: qrPage.captureFrameAndDecode(false)
    }

    Timer {
        id: refocusTimer
        interval: 4000
        running: qrPage.cameraActive && qrPage.autoScanEnabled && !qrPage.pairingBusy
        repeat: true
        onTriggered: qrPage.triggerAutofocus(-1, -1)
    }

    Timer {
        id: focusRingHideTimer
        interval: 1200
        onTriggered: {
            qrPage.tapFocusX = -1;
            qrPage.tapFocusY = -1;
        }
    }

    function updatePreview(rawText) {
        try {
            var p = JSON.parse(rawText.trim());
            if (p && p.v === 1) {
                previewInfo = "PC: " + (p.name || "?") + " · " + p.ip + ":" + p.port + "\nMAC PC: " + p.mac;
                return;
            }
        } catch (e) {}
        previewInfo = "";
    }

    function submitPairing(rawText) {
        var trimmed = (rawText || "").trim();
        if (!trimmed) {
            resultLbl.text = "Wklej lub zeskanuj kod QR (JSON) z aplikacji Smart-Linux.";
            resultLbl.color = "#C0392B";
            return;
        }
        pairingBusy = true;
        resultLbl.text = "Wykonywanie wymiany kluczy X25519 + MAC-HKDF...";
        resultLbl.color = theme.palette.normal.baseText;

        var payload = { qr_json: trimmed };
        var hostOv = overrideHostField.text.trim();
        if (hostOv.length > 0) {
            payload.override_host = hostOv;
        }

        Api.postJson("/api/v1/local/pair/scan", payload, function(err, res) {
            qrPage.pairingBusy = false;
            if (err) {
                resultLbl.text = "Błąd parowania: " + err;
                resultLbl.color = "#C0392B";
                return;
            }
            resultLbl.text = "Sparowano pomyślnie! Pair ID: " + res.pair_id + " (Gen #" + res.key_generation + ")\nPlik skeyx: " + res.file_path;
            resultLbl.color = "#1E8449";
            if (rootRef) {
                rootRef.showBanner("Sparowano z " + res.device_name + " (ID: " + res.pair_id + ")", false);
                rootRef.refreshState();
            }
        });
    }

    Flickable {
        anchors {
            top: qrHeader.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }
        contentHeight: qrCol.height + units.gu(4)
        clip: true

        Column {
            id: qrCol
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: units.gu(2)
            }
            spacing: units.gu(1.3)

            // Camera Preview Box with Tap-to-Focus & QR Aiming Frame
            Rectangle {
                id: previewBox
                width: parent.width
                height: units.gu(38)
                radius: units.gu(1.2)
                color: "#1B2631"
                clip: true

                Item {
                    id: cameraContainer
                    anchors.fill: parent
                }

                // Visual QR aiming frame
                Rectangle {
                    anchors.centerIn: parent
                    width: Math.min(parent.width, parent.height) * 0.68
                    height: width
                    color: "transparent"
                    border.color: qrPage.autoScanEnabled ? "#2ECC71" : "#FFFFFF"
                    border.width: 2
                    radius: units.gu(1)
                    visible: qrPage.cameraActive
                    opacity: 0.85
                }

                // Tap-to-focus ring indicator
                Rectangle {
                    visible: qrPage.tapFocusX >= 0 && qrPage.tapFocusY >= 0
                    x: qrPage.tapFocusX - width / 2
                    y: qrPage.tapFocusY - height / 2
                    width: units.gu(7)
                    height: units.gu(7)
                    radius: width / 2
                    color: "transparent"
                    border.color: "#F39C12"
                    border.width: 2.5
                }

                MouseArea {
                    anchors.fill: parent
                    enabled: qrPage.cameraActive
                    onClicked: {
                        qrPage.tapFocusX = mouse.x;
                        qrPage.tapFocusY = mouse.y;
                        focusRingHideTimer.restart();
                        qrPage.triggerAutofocus(mouse.x / width, mouse.y / height);
                    }
                }

                Label {
                    anchors.centerIn: parent
                    width: parent.width - units.gu(4)
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    color: "#ECF0F1"
                    visible: !qrPage.cameraActive
                    text: qrPage.cameraStatusText
                }
            }

            Label {
                width: parent.width
                wrapMode: Text.WordWrap
                fontSize: Label.Small
                text: qrPage.cameraStatusText
            }

            // Camera Focus & Scan Controls
            RowLayout {
                width: parent.width
                spacing: units.gu(0.8)
                visible: qrPage.cameraActive

                Button {
                    text: "Wyostrz (AF)"
                    Layout.fillWidth: true
                    onClicked: qrPage.triggerAutofocus(0.5, 0.5)
                }
                Button {
                    text: qrPage.focusModeLabel()
                    Layout.fillWidth: true
                    onClicked: {
                        qrPage.focusModeIndex = (qrPage.focusModeIndex + 1) % 3;
                        qrPage.applyFocusMode(qrPage.focusModeIndex, true);
                        qrPage.cameraStatusText = "Tryb ostrości: " + qrPage.focusModeLabel() + " (dotknij podglądu, aby wyostrzyć)";
                    }
                }
                Button {
                    text: qrPage.torchOn ? "Latarka: WŁ" : "Latarka"
                    onClicked: qrPage.toggleTorch()
                }
            }

            RowLayout {
                width: parent.width
                spacing: units.gu(0.8)
                visible: qrPage.cameraActive

                Button {
                    text: qrPage.autoScanEnabled ? "Auto-skan: WŁ" : "Auto-skan: WYŁ"
                    color: qrPage.autoScanEnabled ? LomiriColors.green : theme.palette.normal.base
                    Layout.fillWidth: true
                    onClicked: qrPage.autoScanEnabled = !qrPage.autoScanEnabled
                }
                Button {
                    text: "Skanuj teraz"
                    color: LomiriColors.blue
                    Layout.fillWidth: true
                    onClicked: {
                        qrPage.triggerAutofocus(0.5, 0.5);
                        qrPage.captureFrameAndDecode(true);
                    }
                }
            }

            Label {
                id: resultLbl
                width: parent.width
                wrapMode: Text.WordWrap
                visible: text.length > 0
                text: ""
            }

            // Manual JSON Paste Card (quick tests)
            Label {
                text: "Ręczne wklejenie kodu QR (JSON) do szybkich testów"
                font.bold: true
            }

            TextArea {
                id: jsonInput
                width: parent.width
                height: units.gu(12)
                placeholderText: '{"v":1,"sid":"...","name":"PC","ip":"192.168.1.10","port":48721,"mac":"AA:BB:CC:DD:EE:FF","pub":"...","nonce":"...","exp":...}'
                onTextChanged: qrPage.updatePreview(text)
            }

            Label {
                width: parent.width
                visible: qrPage.previewInfo.length > 0
                wrapMode: Text.WordWrap
                fontSize: Label.Small
                color: "#247FD8"
                text: qrPage.previewInfo
            }

            TextField {
                id: overrideHostField
                width: parent.width
                placeholderText: "Opcjonalnie nadpisz IP PC (np. 10.42.0.1 dla USB tethering)"
            }

            RowLayout {
                width: parent.width
                spacing: units.gu(1)
                Button {
                    text: "Wklej ze schowka"
                    Layout.fillWidth: true
                    onClicked: {
                        if (Clipboard.data && Clipboard.data.text) {
                            jsonInput.text = Clipboard.data.text;
                        }
                    }
                }
                Button {
                    text: "Wyczyść"
                    onClicked: jsonInput.text = ""
                }
                Button {
                    text: "Sparuj teraz"
                    color: LomiriColors.orange
                    enabled: !qrPage.pairingBusy
                    Layout.fillWidth: true
                    onClicked: qrPage.submitPairing(jsonInput.text)
                }
            }
        }
    }
}
