import QtQuick 2.12
import QtQuick.Layouts 1.12
import Lomiri.Components 1.3
import "ApiClient.js" as Api

Page {
    id: updatesPage
    property var rootRef: null
    property var updateInfo: ({})
    property bool busy: false
    property string feedbackText: ""
    property bool feedbackIsError: false

    header: PageHeader {
        id: updHeader
        title: "Aktualizacje (GitHub Releases)"
    }

    function loadStatus() {
        Api.request("GET", "/api/v1/local/updates/status", null, function(err, data) {
            if (!err && data) {
                updatesPage.updateInfo = data;
            }
        });
    }

    function checkNow() {
        updatesPage.busy = true;
        updatesPage.feedbackText = "Sprawdzanie najnowszej wersji na GitHub Releases...";
        updatesPage.feedbackIsError = false;
        Api.postJson("/api/v1/local/updates/check", {}, function(err, data) {
            updatesPage.busy = false;
            if (err) {
                updatesPage.feedbackText = "Błąd sprawdzania: " + err;
                updatesPage.feedbackIsError = true;
                return;
            }
            updatesPage.updateInfo = data || {};
            if (data && data.last_error) {
                updatesPage.feedbackText = data.last_error;
                updatesPage.feedbackIsError = true;
            } else if (data && data.update_available) {
                updatesPage.feedbackText = "Dostępna nowa wersja: v" + data.latest_version + " (" + (data.asset_name || "arm64") + ")";
                updatesPage.feedbackIsError = false;
            } else {
                updatesPage.feedbackText = "Masz już najnowszą wersję (v" + (data.current_version || "1.0.0") + ").";
                updatesPage.feedbackIsError = false;
            }
            if (rootRef) rootRef.refreshState();
        });
    }

    function downloadNow() {
        updatesPage.busy = true;
        updatesPage.feedbackText = "Pobieranie paczki .click (arm64) i weryfikacja SHA-256...";
        updatesPage.feedbackIsError = false;
        Api.postJson("/api/v1/local/updates/download", {}, function(err, data) {
            updatesPage.busy = false;
            if (err) {
                updatesPage.feedbackText = "Błąd pobierania: " + err;
                updatesPage.feedbackIsError = true;
                return;
            }
            updatesPage.updateInfo = data || {};
            updatesPage.feedbackText = "Pobrano pakiet: " + (data.asset_name || "") + "\nGotowy do instalacji.";
            updatesPage.feedbackIsError = false;
            if (rootRef) rootRef.refreshState();
        });
    }

    function installNow() {
        updatesPage.busy = true;
        updatesPage.feedbackText = "Instalowanie paczki .click (com.lomiri.click)...";
        updatesPage.feedbackIsError = false;
        Api.postJson("/api/v1/local/updates/install", {}, function(err, data) {
            updatesPage.busy = false;
            if (err) {
                updatesPage.feedbackText = "Błąd instalacji: " + err;
                updatesPage.feedbackIsError = true;
                return;
            }
            updatesPage.feedbackText = (data && data.message) ? data.message : "Aktualizacja zainstalowana.";
            updatesPage.feedbackIsError = false;
            updatesPage.loadStatus();
            if (rootRef) rootRef.refreshState();
        });
    }

    Component.onCompleted: {
        if (rootRef && rootRef.appState && rootRef.appState.update_status) {
            updatesPage.updateInfo = rootRef.appState.update_status;
        }
        updatesPage.loadStatus();
    }

    Flickable {
        anchors {
            top: updHeader.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }
        contentHeight: updCol.height + units.gu(4)
        clip: true

        Column {
            id: updCol
            anchors {
                top: parent.top
                left: parent.left
                right: parent.right
                margins: units.gu(2)
            }
            spacing: units.gu(1.5)

            Rectangle {
                width: parent.width
                height: infoCol.height + units.gu(3)
                radius: units.gu(1.2)
                color: theme.palette.normal.base
                border.color: theme.palette.normal.baseText
                border.width: 0.3

                Column {
                    id: infoCol
                    anchors {
                        top: parent.top
                        left: parent.left
                        right: parent.right
                        margins: units.gu(1.5)
                    }
                    spacing: units.gu(0.8)

                    Label {
                        text: "SmartLinux-Mobile (unconfined)"
                        fontSize: Label.Large
                        font.bold: true
                    }

                    Label {
                        width: parent.width
                        wrapMode: Text.WordWrap
                        text: "Identyfikator paczki: mobilesmartlinux.stanislaw\n"
                              + "Architektura docelowa: " + (updatesPage.updateInfo.target_arch || "arm64") + "\n"
                              + "Zainstalowana wersja: v" + (updatesPage.updateInfo.current_version || "1.0.0") + "\n"
                              + "Najnowsza wersja: " + (updatesPage.updateInfo.latest_version ? ("v" + updatesPage.updateInfo.latest_version) : "nie sprawdzono") + "\n"
                              + "Repozytorium: " + (updatesPage.updateInfo.repo || "ihusky02/SmartLinux-Touch")
                    }

                    Label {
                        width: parent.width
                        visible: !!(updatesPage.updateInfo.asset_name)
                        wrapMode: Text.WordWrap
                        fontSize: Label.Small
                        color: theme.palette.normal.backgroundSecondaryText
                        text: "Pakiet: " + (updatesPage.updateInfo.asset_name || "")
                              + (updatesPage.updateInfo.asset_size ? (" (" + Math.round(updatesPage.updateInfo.asset_size / 1024) + " KB)") : "")
                              + (updatesPage.updateInfo.downloaded_path ? ("\nPobrano: " + updatesPage.updateInfo.downloaded_path) : "")
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: updatesPage.feedbackText.length > 0 ? fbLbl.implicitHeight + units.gu(2) : 0
                visible: updatesPage.feedbackText.length > 0
                radius: units.gu(1)
                color: updatesPage.feedbackIsError ? "#FDECEC" : "#E8F6EE"
                border.color: updatesPage.feedbackIsError ? "#C0392B" : "#27AE60"
                border.width: 1

                Label {
                    id: fbLbl
                    anchors.centerIn: parent
                    width: parent.width - units.gu(2)
                    wrapMode: Text.WordWrap
                    color: updatesPage.feedbackIsError ? "#922B21" : "#1E8449"
                    text: updatesPage.feedbackText
                }
            }

            Button {
                width: parent.width
                text: updatesPage.busy ? "Trwa operacja..." : "Sprawdź aktualizacje"
                color: LomiriColors.orange
                enabled: !updatesPage.busy
                onClicked: updatesPage.checkNow()
            }

            Button {
                width: parent.width
                text: "Pobierz paczkę .click (arm64)"
                color: LomiriColors.blue
                enabled: !updatesPage.busy && !!(updatesPage.updateInfo.asset_url)
                onClicked: updatesPage.downloadNow()
            }

            Button {
                width: parent.width
                text: "Zainstaluj pobraną aktualizację"
                color: LomiriColors.green
                enabled: !updatesPage.busy && (!!(updatesPage.updateInfo.downloaded_path) || !!(updatesPage.updateInfo.asset_url))
                onClicked: updatesPage.installNow()
            }

            Button {
                width: parent.width
                text: "Otwórz GitHub Releases w przeglądarce"
                onClicked: Qt.openUrlExternally(updatesPage.updateInfo.release_url || "https://github.com/ihusky02/SmartLinux-Touch/releases")
            }

            Rectangle {
                width: parent.width
                visible: !!(updatesPage.updateInfo.release_notes)
                height: notesLbl.implicitHeight + units.gu(3)
                radius: units.gu(1)
                color: theme.palette.normal.base

                Label {
                    id: notesLbl
                    anchors {
                        top: parent.top
                        left: parent.left
                        right: parent.right
                        margins: units.gu(1.5)
                    }
                    wrapMode: Text.WordWrap
                    fontSize: Label.Small
                    text: "Opis wydania:\n" + (updatesPage.updateInfo.release_notes || "")
                }
            }
        }
    }
}
