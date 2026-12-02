import QtQuick 2.12
import QtQuick.Layouts 1.12
import Lomiri.Components 1.3
import Lomiri.Components.Popups 1.3
import "ApiClient.js" as Api

Page {
    id: devicesPage
    property var rootRef: null
    property string feedbackText: ""

    header: PageHeader {
        id: devHeader
        title: "Sparowane urządzenia (skeyx)"
        trailingActionBar.actions: [
            Action {
                iconName: "reload"
                text: "Odśwież"
                onTriggered: if (rootRef) rootRef.refreshState()
            }
        ]
    }

    function verifyKey(pairId) {
        feedbackText = "Weryfikowanie zgodności klucza skeyx z PC...";
        Api.postJson("/api/v1/local/pair/verify", { pair_id: pairId }, function(err, res) {
            if (err) {
                feedbackText = "Błąd weryfikacji: " + err;
                return;
            }
            if (res.status === "verified") {
                feedbackText = "Klucz zweryfikowany na PC (Gen #" + res.key_generation + ").";
            } else if (res.repair_required) {
                feedbackText = "Wymagane ponowne parowanie QR (" + (res.code || res.status) + "): " + (res.error || "");
            } else {
                feedbackText = "Status weryfikacji: " + (res.error || res.status);
            }
        });
    }

    function unpairDevice(pairId) {
        Api.deleteReq("/api/v1/local/pair/" + pairId, function(err, res) {
            if (err) {
                feedbackText = "Błąd rozparowania: " + err;
                return;
            }
            feedbackText = "Rozparowano " + pairId + (res.pc_notified ? " (PC powiadomiony)." : " (klucz usunięty lokalnie).");
            if (rootRef) {
                rootRef.refreshState();
            }
        });
    }

    function wipeAllKeys() {
        Api.postJson("/api/v1/local/pair/wipe", {}, function(err, res) {
            if (err) {
                feedbackText = "Błąd czyszczenia: " + err;
                return;
            }
            feedbackText = "Wyczyszczono pliki skeyx (" + (res.removed || 0) + ").";
            if (rootRef) {
                rootRef.refreshState();
            }
        });
    }

    Component {
        id: confirmWipeDialog
        Dialog {
            id: dlg
            title: "Wyczyścić wszystkie klucze skeyx?"
            text: "Wszystkie zapisane oraz nieczytelne pliki kluczy z folderu skeyx zostaną bezpiecznie nadpisane i usunięte."
            Button {
                text: "Wyczyść i usuń"
                color: LomiriColors.red
                onClicked: {
                    PopupUtils.close(dlg);
                    devicesPage.wipeAllKeys();
                }
            }
            Button {
                text: "Anuluj"
                onClicked: PopupUtils.close(dlg)
            }
        }
    }

    Flickable {
        anchors {
            top: devHeader.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }
        contentHeight: devCol.height + units.gu(4)
        clip: true

        Column {
            id: devCol
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: units.gu(2)
            }
            spacing: units.gu(1.5)

            Label {
                width: parent.width
                wrapMode: Text.WordWrap
                fontSize: Label.Small
                color: theme.palette.normal.backgroundSecondaryText
                text: "Magazyn skeyx: " + (rootRef && rootRef.appState.skeyx_dir ? rootRef.appState.skeyx_dir : "~/.local/share/smartlinux.ihusky02/skeyx")
            }

            Label {
                width: parent.width
                visible: devicesPage.feedbackText.length > 0
                wrapMode: Text.WordWrap
                font.bold: true
                text: devicesPage.feedbackText
            }

            Label {
                width: parent.width
                visible: rootRef && (rootRef.appState.corrupted_skeyx_files || []).length > 0
                wrapMode: Text.WordWrap
                color: "#C0392B"
                text: "Wykryto nieczytelne pliki skeyx (" + ((rootRef && rootRef.appState.corrupted_skeyx_files) ? rootRef.appState.corrupted_skeyx_files.length : 0) + ") — np. po reinstalacji systemu. Użyj resetu lub zeskanuj nowy QR."
            }

            Label {
                width: parent.width
                visible: !rootRef || (rootRef.appState.paired_devices || []).length === 0
                wrapMode: Text.WordWrap
                text: "Brak sparowanych komputerów w folderze skeyx."
            }

            Repeater {
                model: rootRef ? (rootRef.appState.paired_devices || []) : []
                delegate: Rectangle {
                    width: parent.width
                    height: itemCol.height + units.gu(2.5)
                    radius: units.gu(1)
                    color: theme.palette.normal.base
                    border.color: theme.palette.normal.baseText
                    border.width: 0.3

                    Column {
                        id: itemCol
                        anchors {
                            top: parent.top
                            left: parent.left
                            right: parent.right
                            margins: units.gu(1.2)
                        }
                        spacing: units.gu(0.8)

                        Label {
                            text: modelData.device_name + " (Gen #" + modelData.key_generation + ")"
                            font.bold: true
                        }
                        Label {
                            width: parent.width
                            wrapMode: Text.WordWrap
                            fontSize: Label.Small
                            text: "Pair ID: " + modelData.pair_id
                                  + " · Endpoint: " + modelData.peer_ip + ":" + modelData.peer_port
                                  + "\nMAC PC: " + modelData.mac_pc + " ↔ MAC Telefon: " + modelData.mac_phone
                                  + "\nSzyfrowanie: " + modelData.cipher + " (" + modelData.kdf + ")"
                        }
                        RowLayout {
                            width: parent.width
                            spacing: units.gu(1)
                            Button {
                                text: "Weryfikuj z PC"
                                Layout.fillWidth: true
                                onClicked: devicesPage.verifyKey(modelData.pair_id)
                            }
                            Button {
                                text: "Rozparuj"
                                color: LomiriColors.red
                                Layout.fillWidth: true
                                onClicked: devicesPage.unpairDevice(modelData.pair_id)
                            }
                        }
                    }
                }
            }

            Button {
                width: parent.width
                text: "Wyczyść wszystkie klucze (skeyx)"
                color: LomiriColors.red
                onClicked: PopupUtils.open(confirmWipeDialog)
            }
        }
    }
}
