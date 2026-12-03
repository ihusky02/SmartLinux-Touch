import QtQuick 2.12
import QtQuick.Layouts 1.12
import Lomiri.Components 1.3
import "ApiClient.js" as Api

MainView {
    id: root
    objectName: "mainView"
    applicationName: "mobilesmartlinux.stanislaw"
    automaticOrientation: true

    width: units.gu(45)
    height: units.gu(78)

    property var appState: ({})
    property bool daemonOnline: false
    property string statusBanner: ""
    property bool statusIsError: false

    function refreshState() {
        Api.getState(function(err, data) {
            if (err) {
                root.daemonOnline = false;
                root.statusBanner = err;
                root.statusIsError = true;
                return;
            }
            root.daemonOnline = true;
            root.appState = data;
            if (root.statusIsError) {
                root.statusBanner = "";
                root.statusIsError = false;
            }
        });
    }

    function showBanner(msg, isError) {
        root.statusBanner = msg;
        root.statusIsError = !!isError;
    }

    function updatePermission(key, value) {
        var payload = {};
        payload[key] = value;
        Api.postJson("/api/v1/local/permissions", payload, function(err, _res) {
            if (err) {
                showBanner(err, true);
            } else {
                showBanner("Zaktualizowano uprawnienia: " + key, false);
                refreshState();
            }
        });
    }

    function hfpAction(action, extra) {
        var payload = extra || {};
        payload.action = action;
        Api.postJson("/api/v1/local/bluetooth/hfp", payload, function(err, _res) {
            if (err) {
                showBanner(err, true);
            } else {
                showBanner("Bluetooth HFP zaktualizowany", false);
                refreshState();
            }
        });
    }

    Timer {
        id: pollTimer
        interval: 3000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refreshState()
    }

    PageStack {
        id: pageStack
        Component.onCompleted: push(mainPage)
    }

    Page {
        id: mainPage
        visible: false

        header: PageHeader {
            id: pageHeader
            title: "SmartLinux-Mobile"
            subtitle: root.daemonOnline
                      ? ("Mostek unconfined v" + (root.appState.version || "1.0.0") + " (" + (root.appState.arch || "arm64") + ")")
                      : "Łączenie z demonem..."

            trailingActionBar.actions: [
                Action {
                    iconName: "camera-app-symbolic"
                    text: "Paruj QR"
                    onTriggered: pageStack.push(Qt.resolvedUrl("PairQrPage.qml"), { rootRef: root })
                },
                Action {
                    iconName: "computer-symbolic"
                    text: "Sparowane"
                    onTriggered: pageStack.push(Qt.resolvedUrl("PairedDevicesPage.qml"), { rootRef: root })
                },
                Action {
                    iconName: "sync-updating"
                    text: "Aktualizacje"
                    onTriggered: pageStack.push(Qt.resolvedUrl("UpdatesPage.qml"), { rootRef: root })
                },
                Action {
                    iconName: "security-high-symbolic"
                    text: "Uprawnienia"
                    onTriggered: pageStack.push(Qt.resolvedUrl("PermissionsPage.qml"), { rootRef: root })
                },
                Action {
                    iconName: "settings"
                    text: "Ustawienia"
                    onTriggered: pageStack.push(Qt.resolvedUrl("SettingsPage.qml"), { rootRef: root })
                }
            ]
        }

        Flickable {
            anchors {
                top: pageHeader.bottom
                left: parent.left
                right: parent.right
                bottom: parent.bottom
            }
            contentHeight: contentCol.height + units.gu(4)
            clip: true

            Column {
                id: contentCol
                anchors {
                    top: parent.top
                    left: parent.left
                    right: parent.right
                    margins: units.gu(2)
                }
                spacing: units.gu(1.8)

                // Feedback banner
                Rectangle {
                    width: parent.width
                    height: root.statusBanner.length > 0 ? bannerLbl.implicitHeight + units.gu(2) : 0
                    visible: root.statusBanner.length > 0
                    radius: units.gu(1)
                    color: root.statusIsError ? "#FDECEC" : "#E8F6EE"
                    border.color: root.statusIsError ? "#C0392B" : "#27AE60"
                    border.width: 1

                    Label {
                        id: bannerLbl
                        anchors.centerIn: parent
                        width: parent.width - units.gu(2)
                        wrapMode: Text.WordWrap
                        color: root.statusIsError ? "#922B21" : "#1E8449"
                        text: root.statusBanner
                    }
                }

                // Update available banner (GitHub Releases)
                Rectangle {
                    width: parent.width
                    visible: !!(root.appState.update_status && root.appState.update_status.update_available)
                    height: visible ? updBannerCol.height + units.gu(2.4) : 0
                    radius: units.gu(1)
                    color: "#EAF4FC"
                    border.color: "#2980B9"
                    border.width: 1

                    Column {
                        id: updBannerCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.2)
                        }
                        spacing: units.gu(0.8)

                        Label {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            font.bold: true
                            color: "#1B4F72"
                            text: "Dostępna aktualizacja v" + ((root.appState.update_status && root.appState.update_status.latest_version) || "")
                        }
                        Button {
                            width: parent.width
                            text: "Pobierz i zainstaluj z GitHub Releases"
                            color: LomiriColors.blue
                            onClicked: pageStack.push(Qt.resolvedUrl("UpdatesPage.qml"), { rootRef: root })
                        }
                    }
                }

                // 1. PC Connection Status Card
                Rectangle {
                    width: parent.width
                    height: pcCol.height + units.gu(3)
                    radius: units.gu(1.2)
                    color: theme.palette.normal.base
                    border.color: theme.palette.normal.baseText
                    border.width: 0.3

                    Column {
                        id: pcCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.5)
                        }
                        spacing: units.gu(1)

                        RowLayout {
                            width: parent.width
                            Label {
                                text: "Połączenie z komputerem PC"
                                fontSize: Label.Large
                                font.bold: true
                                Layout.fillWidth: true
                            }
                            Rectangle {
                                radius: units.gu(1)
                                color: (root.appState.websocket_client_count || 0) > 0 ? "#27AE60" : ((root.appState.paired_devices || []).length > 0 ? "#2980B9" : "#7F8C8D")
                                width: statusPillLbl.implicitWidth + units.gu(2)
                                height: units.gu(3)
                                Label {
                                    id: statusPillLbl
                                    anchors.centerIn: parent
                                    color: "white"
                                    fontSize: Label.Small
                                    text: (root.appState.websocket_client_count || 0) > 0
                                          ? "Połączono (" + root.appState.websocket_client_count + ")"
                                          : ((root.appState.paired_devices || []).length > 0 ? "Sparowano (skeyx)" : "Niesparowano")
                                }
                            }
                        }

                        Label {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            text: {
                                var devs = root.appState.paired_devices || [];
                                if (devs.length === 0) {
                                    return "Brak sparowanego komputera. Zeskanuj kod QR z aplikacji Smart-Linux na Ubuntu.";
                                }
                                var pc = devs[0];
                                return pc.device_name + " (" + pc.peer_ip + ":" + pc.peer_port + ")\n"
                                       + "Pair ID: " + pc.pair_id + " · Gen #" + pc.key_generation + " · " + pc.cipher;
                            }
                        }

                        Label {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            fontSize: Label.Small
                            color: theme.palette.normal.backgroundSecondaryText
                            text: {
                                var dev = root.appState.device || {};
                                return "Telefon: " + (dev.deviceName || "Ubuntu Touch")
                                       + " · IP: " + (dev.ipAddress || "127.0.0.1")
                                       + " · MAC: " + (dev.macAddress || "--")
                                       + " · Bateria: " + (dev.batteryLevel !== undefined ? dev.batteryLevel + "%" : "--");
                            }
                        }

                        RowLayout {
                            width: parent.width
                            spacing: units.gu(1)
                            Button {
                                text: "Skanuj kod QR"
                                color: LomiriColors.orange
                                Layout.fillWidth: true
                                onClicked: pageStack.push(Qt.resolvedUrl("PairQrPage.qml"), { rootRef: root })
                            }
                            Button {
                                text: "Klucze skeyx"
                                Layout.fillWidth: true
                                onClicked: pageStack.push(Qt.resolvedUrl("PairedDevicesPage.qml"), { rootRef: root })
                            }
                        }
                    }
                }

                // 2. Bluetooth HFP Card
                Rectangle {
                    width: parent.width
                    height: hfpCol.height + units.gu(3)
                    radius: units.gu(1.2)
                    color: theme.palette.normal.base
                    border.color: theme.palette.normal.baseText
                    border.width: 0.3

                    Column {
                        id: hfpCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.5)
                        }
                        spacing: units.gu(1)

                        RowLayout {
                            width: parent.width
                            Label {
                                text: "Bluetooth HFP (Audio na PC)"
                                fontSize: Label.Large
                                font.bold: true
                                Layout.fillWidth: true
                            }
                            Rectangle {
                                radius: units.gu(1)
                                color: (root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.audio_routed_to_pc)
                                       ? "#27AE60"
                                       : ((root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.hfp_connected) ? "#2980B9" : "#7F8C8D")
                                width: hfpBadgeLbl.implicitWidth + units.gu(2)
                                height: units.gu(3)
                                Label {
                                    id: hfpBadgeLbl
                                    anchors.centerIn: parent
                                    color: "white"
                                    fontSize: Label.Small
                                    text: (root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.audio_routed_to_pc)
                                          ? "Audio → PC"
                                          : ((root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.hfp_connected) ? "HFP Połączony" : "Rozłączony")
                                }
                            }
                        }

                        Label {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            fontSize: Label.Small
                            text: {
                                var hfp = root.appState.bluetooth_hfp || {};
                                var dev = hfp.active_device;
                                var devTxt = dev ? (dev.name + " [" + dev.address + "]") : "Brak aktywnego połączenia HFP";
                                return "Urządzenie PC: " + devTxt
                                       + "\nTrasa audio: " + (hfp.audio_routed_to_pc ? "Komputer PC (mikrofon + głośniki HFP)" : "Słuchawka telefonu")
                                       + " · Tryb: " + (hfp.backend_mode || "--");
                            }
                        }

                        RowLayout {
                            width: parent.width
                            spacing: units.gu(1)
                            Button {
                                text: (root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.hfp_connected)
                                      ? "Rozłącz HFP"
                                      : "Połącz HFP z PC"
                                Layout.fillWidth: true
                                onClicked: {
                                    var conn = root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.hfp_connected;
                                    root.hfpAction(conn ? "disconnect" : "connect", {});
                                }
                            }
                            Button {
                                text: (root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.audio_routed_to_pc)
                                      ? "Audio → Telefon"
                                      : "Audio → PC (HFP)"
                                color: LomiriColors.blue
                                Layout.fillWidth: true
                                onClicked: {
                                    var routed = root.appState.bluetooth_hfp && root.appState.bluetooth_hfp.audio_routed_to_pc;
                                    root.hfpAction("route", { route_to_pc: !routed });
                                }
                            }
                        }
                    }
                }

                // 3. Permission Switches Card
                Rectangle {
                    width: parent.width
                    height: permCol.height + units.gu(3)
                    radius: units.gu(1.2)
                    color: theme.palette.normal.base
                    border.color: theme.palette.normal.baseText
                    border.width: 0.3

                    Column {
                        id: permCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.5)
                        }
                        spacing: units.gu(1)

                        Label {
                            text: "Uprawnienia mostka"
                            fontSize: Label.Large
                            font.bold: true
                        }

                        ListItem {
                            height: units.gu(6)
                            ListItemLayout {
                                title.text: "Połączenia głosowe (oFono)"
                                subtitle.text: "Dzwonienie, odbieranie i status rozmowy"
                                Switch {
                                    SlotsLayout.position: SlotsLayout.Trailing
                                    checked: root.appState.permissions ? root.appState.permissions.calls : true
                                    onClicked: root.updatePermission("calls", checked)
                                }
                            }
                        }

                        ListItem {
                            height: units.gu(6)
                            ListItemLayout {
                                title.text: "Wiadomości SMS, MMS i Emoji"
                                subtitle.text: "oFono, history-service, nuntium i szkice"
                                Switch {
                                    SlotsLayout.position: SlotsLayout.Trailing
                                    checked: root.appState.permissions ? root.appState.permissions.sms_mms : true
                                    onClicked: root.updatePermission("sms_mms", checked)
                                }
                            }
                        }

                        ListItem {
                            height: units.gu(6)
                            ListItemLayout {
                                title.text: "Powiadomienia → Zasobnik PC"
                                subtitle.text: "Przekazywanie i odrzucanie powiadomień"
                                Switch {
                                    SlotsLayout.position: SlotsLayout.Trailing
                                    checked: root.appState.permissions ? root.appState.permissions.notifications : true
                                    onClicked: root.updatePermission("notifications", checked)
                                }
                            }
                        }

                        ListItem {
                            height: units.gu(6)
                            ListItemLayout {
                                title.text: "Bluetooth HFP (audio na PC)"
                                subtitle.text: "Przekierowanie dźwięku rozmów przez BlueZ HFP"
                                Switch {
                                    SlotsLayout.position: SlotsLayout.Trailing
                                    checked: root.appState.permissions ? root.appState.permissions.bluetooth_hfp : true
                                    onClicked: root.updatePermission("bluetooth_hfp", checked)
                                }
                            }
                        }

                        ListItem {
                            height: units.gu(6)
                            divider.visible: false
                            ListItemLayout {
                                title.text: "Dostęp i transfer plików (unconfined)"
                                subtitle.text: "Przeglądanie, pobieranie i wysyłanie plików z PC"
                                Switch {
                                    SlotsLayout.position: SlotsLayout.Trailing
                                    checked: root.appState.permissions ? root.appState.permissions.files : true
                                    onClicked: root.updatePermission("files", checked)
                                }
                            }
                        }
                    }
                }

                // 4. Quick Test / Simulation & Activity Feed
                Rectangle {
                    width: parent.width
                    height: simCol.height + units.gu(3)
                    radius: units.gu(1.2)
                    color: theme.palette.normal.base
                    border.color: theme.palette.normal.baseText
                    border.width: 0.3

                    Column {
                        id: simCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.5)
                        }
                        spacing: units.gu(1)

                        Label {
                            text: "Szybkie testy i zdarzenia push"
                            fontSize: Label.Large
                            font.bold: true
                        }

                        RowLayout {
                            width: parent.width
                            spacing: units.gu(1)
                            Button {
                                text: "Test połączenia"
                                Layout.fillWidth: true
                                onClicked: Api.postJson("/api/v1/local/simulate/call", {}, function(e) {
                                    if (e) root.showBanner(e, true); else root.refreshState();
                                })
                            }
                            Button {
                                text: "Test SMS 😊"
                                Layout.fillWidth: true
                                onClicked: Api.postJson("/api/v1/local/simulate/sms", {}, function(e) {
                                    if (e) root.showBanner(e, true); else root.refreshState();
                                })
                            }
                            Button {
                                text: "Test powiad."
                                Layout.fillWidth: true
                                onClicked: Api.postJson("/api/v1/local/simulate/notification", {}, function(e) {
                                    if (e) root.showBanner(e, true); else root.refreshState();
                                })
                            }
                        }

                        Repeater {
                            model: (root.appState.recent_events || []).slice(0, 5)
                            delegate: Label {
                                width: parent.width
                                wrapMode: Text.WordWrap
                                fontSize: Label.Small
                                text: "• [" + modelData.type + "] " + modelData.summary
                            }
                        }
                    }
                }
            }
        }
    }
}
