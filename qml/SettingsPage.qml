import QtQuick 2.12
import QtQuick.Layouts 1.12
import Lomiri.Components 1.3
import "ApiClient.js" as Api

Page {
    id: settingsPage
    property var rootRef: null
    property string savedNote: ""

    header: PageHeader {
        id: setHeader
        title: "Ustawienia SmartLinux-Mobile"
    }

    function saveSettings() {
        var cfg = (rootRef && rootRef.appState.config) ? rootRef.appState.config : {};
        var appsRaw = filterAppsField.text.split(",");
        var appsList = [];
        for (var i = 0; i < appsRaw.length; i++) {
            var s = appsRaw[i].trim();
            if (s.length > 0) appsList.push(s);
        }

        var payload = {
            device_name: devNameField.text.trim(),
            port: parseInt(portField.text) || 48722,
            auto_route_hfp: autoHfpSwitch.checked,
            bluetooth_preferred_mac: btMacField.text.trim(),
            do_not_disturb: dndSwitch.checked,
            notification_filter_apps: appsList,
            simulation_fallback: simSwitch.checked,
            auto_check_updates: autoUpdSwitch.checked,
            github_repo: githubRepoField.text.trim(),
            files_root: filesRootField.text.trim()
        };

        Api.postJson("/api/v1/local/settings", payload, function(err, _res) {
            if (err) {
                savedNote = "Błąd zapisu: " + err;
                return;
            }
            savedNote = "Zapisano ustawienia.";
            if (rootRef) {
                rootRef.showBanner("Ustawienia zapisane.", false);
                rootRef.refreshState();
            }
        });
    }

    Flickable {
        anchors {
            top: setHeader.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }
        contentHeight: setCol.height + units.gu(4)
        clip: true

        Column {
            id: setCol
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: units.gu(2)
            }
            spacing: units.gu(1.3)

            Label {
                text: "Nazwa telefonu wyświetlana na PC"
                font.bold: true
            }
            TextField {
                id: devNameField
                width: parent.width
                text: (rootRef && rootRef.appState.config) ? (rootRef.appState.config.device_name || "Ubuntu Touch") : "Ubuntu Touch"
            }

            Label {
                text: "Port serwera REST / WebSocket (domyślnie 48722)"
                font.bold: true
            }
            TextField {
                id: portField
                width: parent.width
                inputMethodHints: Qt.ImhDigitsOnly
                text: (rootRef && rootRef.appState.config && rootRef.appState.config.port) ? String(rootRef.appState.config.port) : "48722"
            }

            ListItem {
                ListItemLayout {
                    title.text: "Automatycznie kieruj rozmowy na Bluetooth HFP"
                    subtitle.text: "Przekieruj dźwięk na PC podczas odbierania/dzwonienia"
                    Switch {
                        id: autoHfpSwitch
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: (rootRef && rootRef.appState.config) ? !!rootRef.appState.config.auto_route_hfp : true
                    }
                }
            }

            Label {
                text: "Preferowany adres MAC Bluetooth komputera (HFP)"
                font.bold: true
            }
            TextField {
                id: btMacField
                width: parent.width
                placeholderText: "np. 10:20:30:40:50:60 (puste = wykryj automatycznie)"
                text: (rootRef && rootRef.appState.config) ? (rootRef.appState.config.bluetooth_preferred_mac || "") : ""
            }

            ListItem {
                ListItemLayout {
                    title.text: "Tryb Nie przeszkadzać (DND)"
                    subtitle.text: "Wstrzymuje przesyłanie powiadomień na komputer PC"
                    Switch {
                        id: dndSwitch
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: (rootRef && rootRef.appState.config) ? !!rootRef.appState.config.do_not_disturb : false
                    }
                }
            }

            Label {
                text: "Filtrowane aplikacje (oddzielone przecinkami)"
                font.bold: true
            }
            TextField {
                id: filterAppsField
                width: parent.width
                placeholderText: "np. dekko2, teleports"
                text: (rootRef && rootRef.appState.config && rootRef.appState.config.notification_filter_apps)
                      ? rootRef.appState.config.notification_filter_apps.join(", ")
                      : ""
            }

            ListItem {
                ListItemLayout {
                    title.text: "Tryb symulacji gdy brak D-Bus"
                    subtitle.text: "Pozwala na testowanie na desktopie lub bez modemu"
                    Switch {
                        id: simSwitch
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: (rootRef && rootRef.appState.config) ? !!rootRef.appState.config.simulation_fallback : true
                    }
                }
            }

            ListItem {
                ListItemLayout {
                    title.text: "Automatycznie sprawdzaj aktualizacje"
                    subtitle.text: "Sprawdza GitHub Releases przy starcie usługi"
                    Switch {
                        id: autoUpdSwitch
                        SlotsLayout.position: SlotsLayout.Trailing
                        checked: (rootRef && rootRef.appState.config) ? !!rootRef.appState.config.auto_check_updates : true
                    }
                }
            }

            Label {
                text: "Repozytorium GitHub do aktualizacji"
                font.bold: true
            }
            TextField {
                id: githubRepoField
                width: parent.width
                placeholderText: "ihusky02/SmartLinux-Touch"
                text: (rootRef && rootRef.appState.config && rootRef.appState.config.github_repo)
                      ? rootRef.appState.config.github_repo
                      : "ihusky02/SmartLinux-Touch"
            }

            Label {
                text: "Katalog główny dla dostępu do plików (puste = katalog domowy)"
                font.bold: true
            }
            TextField {
                id: filesRootField
                width: parent.width
                placeholderText: "/home/phablet"
                text: (rootRef && rootRef.appState.config && rootRef.appState.config.files_root)
                      ? rootRef.appState.config.files_root
                      : ""
            }

            Button {
                width: parent.width
                text: "Sprawdź aktualizacje (GitHub Releases)"
                color: LomiriColors.blue
                onClicked: pageStack.push(Qt.resolvedUrl("UpdatesPage.qml"), { rootRef: rootRef })
            }

            Button {
                width: parent.width
                text: "Zapisz ustawienia"
                color: LomiriColors.orange
                onClicked: settingsPage.saveSettings()
            }

            Label {
                width: parent.width
                visible: settingsPage.savedNote.length > 0
                color: "#1E8449"
                text: settingsPage.savedNote
            }

            Rectangle {
                width: parent.width
                height: svcNote.implicitHeight + units.gu(2.5)
                radius: units.gu(1)
                color: theme.palette.normal.base
                Label {
                    id: svcNote
                    anchors {
                        top: parent.top
                        left: parent.left
                        right: parent.right
                        margins: units.gu(1.2)
                    }
                    wrapMode: Text.WordWrap
                    fontSize: Label.Small
                    text: "Usługa tła systemd --user: smartlinux-bridge.service utrzymuje mostek WebSocket i D-Bus nawet gdy aplikacja QML zostanie zminimalizowana w Lomiri."
                }
            }
        }
    }
}
