import QtQuick 2.12
import Lomiri.Components 1.3

Page {
    id: permsPage
    property var rootRef: null

    header: PageHeader {
        id: permHeader
        title: "Uprawnienia i adaptery D-Bus"
    }

    Flickable {
        anchors {
            top: permHeader.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }
        contentHeight: col.height + units.gu(4)
        clip: true

        Column {
            id: col
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: units.gu(2)
            }
            spacing: units.gu(1.2)

            Label {
                width: parent.width
                wrapMode: Text.WordWrap
                text: "Przełączniki natychmiast blokują lub odblokowują dostęp komputera PC do poszczególnych podsystemów Ubuntu Touch."
            }

            ListItem {
                ListItemLayout {
                    title.text: "Połączenia głosowe (oFono)"
                    subtitle.text: "Tryb: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.calls : "--")
                    Switch {
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: rootRef && rootRef.appState.permissions ? rootRef.appState.permissions.calls : true
                        onClicked: if (rootRef) rootRef.updatePermission("calls", checked)
                    }
                }
            }

            ListItem {
                ListItemLayout {
                    title.text: "SMS / MMS / Szkice (oFono, history-service, nuntium)"
                    subtitle.text: "SMS: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.sms : "--")
                                   + " · Historia: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.history : "--")
                                   + " · MMS: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.mms : "--")
                    Switch {
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: rootRef && rootRef.appState.permissions ? rootRef.appState.permissions.sms_mms : true
                        onClicked: if (rootRef) rootRef.updatePermission("sms_mms", checked)
                    }
                }
            }

            ListItem {
                ListItemLayout {
                    title.text: "Powiadomienia (Freedesktop / Lomiri Postal)"
                    subtitle.text: "Tryb: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.notifications : "--")
                    Switch {
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: rootRef && rootRef.appState.permissions ? rootRef.appState.permissions.notifications : true
                        onClicked: if (rootRef) rootRef.updatePermission("notifications", checked)
                    }
                }
            }

            ListItem {
                ListItemLayout {
                    title.text: "Bluetooth HFP (BlueZ + PulseAudio)"
                    subtitle.text: "Tryb: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.bluetooth_hfp : "--")
                    Switch {
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: rootRef && rootRef.appState.permissions ? rootRef.appState.permissions.bluetooth_hfp : true
                        onClicked: if (rootRef) rootRef.updatePermission("bluetooth_hfp", checked)
                    }
                }
            }

            ListItem {
                ListItemLayout {
                    title.text: "Dostęp i transfer plików (unconfined)"
                    subtitle.text: "Tryb: " + ((rootRef && rootRef.appState.adapters) ? rootRef.appState.adapters.files : "--")
                                   + " · Katalog: " + ((rootRef && rootRef.appState.storage) ? rootRef.appState.storage.root : "~")
                    Switch {
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: rootRef && rootRef.appState.permissions ? rootRef.appState.permissions.files : true
                        onClicked: if (rootRef) rootRef.updatePermission("files", checked)
                    }
                }
            }

            ListItem {
                divider.visible: false
                ListItemLayout {
                    title.text: "Aktualizacje (GitHub Releases)"
                    subtitle.text: "Repo: " + ((rootRef && rootRef.appState.update_status) ? rootRef.appState.update_status.repo : "ihusky02/SmartLinux-Touch")
                                   + " · v" + ((rootRef && rootRef.appState.version) ? rootRef.appState.version : "1.0.0")
                }
            }
        }
    }
}
