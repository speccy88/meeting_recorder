import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

ApplicationWindow {
    id: window
    width: 1320
    height: 840
    minimumWidth: 920
    minimumHeight: 620
    visible: true
    title: "Meeting Recorder"

    readonly property var s: recorderApp.state
    readonly property bool fr: s.preferences.language === "fr"
    readonly property bool dark: s.preferences.theme === "dark" ||
                                 (s.preferences.theme === "system" && Qt.styleHints.colorScheme === Qt.Dark)
    readonly property color canvas: dark ? "#141b23" : "#f4f7f9"
    readonly property color panel: dark ? "#202a34" : "#ffffff"
    readonly property color border: dark ? "#364756" : "#dbe3ea"
    readonly property color ink: dark ? "#eef4f7" : "#182936"
    readonly property color muted: dark ? "#aebdca" : "#526777"
    readonly property color accent: dark ? "#77dfc1" : "#146c61"
    readonly property color rail: "#142935"
    readonly property bool active: !!s.recordingId

    property string page: "library"
    property string detail: "transcript"
    property string toast: ""
    property string pendingDelete: ""
    property var promptDraft: ({})
    property var pendingSegment: ({})
    property string pendingFileAction: ""
    property string pendingFileKind: ""
    property string pendingResult: ""
    property string transferPassword: ""
    property string pendingProvider: ""
    property var authorizedAction: null
    property string integrationKind: "notion"
    property bool microphoneEnabled: true
    property bool systemEnabled: true
    property string microphoneDevice: "default"
    property string systemSource: "all"

    color: canvas
    palette.window: canvas
    palette.base: panel
    palette.text: ink
    palette.windowText: ink
    palette.button: panel
    palette.buttonText: ink
    palette.highlight: accent

    function t(en, french) { return fr ? french : en }
    function sourceChoices(devices, defaultId, defaultLabel, selectedId) {
        const choices = [{id: defaultId, name: defaultLabel, available: true}]
        for (const device of devices || []) {
            if (device.id && device.id !== defaultId && device.id !== "default")
                choices.push({id: device.id, name: device.name, available: true})
        }
        if (!choices.some(function(device) { return device.id === selectedId }))
            choices.push({id: selectedId, name: t("Previously selected source unavailable", "Source sélectionnée indisponible"), available: false})
        return choices
    }
    function clock(ms) {
        const seconds = Math.floor((ms || 0) / 1000)
        const minutes = Math.floor(seconds / 60)
        return String(minutes).padStart(2, "0") + ":" + String(seconds % 60).padStart(2, "0")
    }
    function notify(text, sticky) {
        toast = text
        if (!sticky) toastTimer.restart()
        else toastTimer.stop()
    }
    function authorize(provider, action) {
        if (provider === "openai" || provider === "remote") {
            if (s.preferences.offline) {
                notify(t("Turn off Offline mode in Settings to connect.",
                         "Désactivez le mode hors ligne dans les réglages."), false)
                return
            }
            pendingProvider = provider
            authorizedAction = action
            consentDialog.open()
        } else {
            action(false)
        }
    }
    function selectMeeting(mid) {
        recorderApp.select_meeting(mid)
        detail = "transcript"
        page = "library"
    }
    function promptEditor(existing) {
        promptDraft = existing || {}
        promptDialog.open()
    }
    function transfer(action) {
        pendingFileAction = action
        transferPassword = ""
        transferDialog.open()
    }
    function contentExport(kind, result) {
        pendingFileAction = "content"
        pendingFileKind = kind
        pendingResult = result || ""
        if (kind === "transcript") saveFile.nameFilters = ["Markdown (*.md)", "Text (*.txt)", "JSON (*.json)", "SubRip (*.srt)", "WebVTT (*.vtt)"]
        else if (kind === "audio") saveFile.nameFilters = ["FLAC (*.flac)", "WAV (*.wav)"]
        else saveFile.nameFilters = ["Markdown (*.md)", "HTML (*.html)", "JSON (*.json)", "Word (*.docx)", "PDF (*.pdf)"]
        saveFile.open()
    }

    Connections {
        target: recorderApp
        function onMessage(value) { window.notify(value, false) }
        function onFatal(value) { window.notify(value, true) }
        function onStateChanged() {
            if (window.s.merge && !mergeDialog.opened) mergeDialog.open()
            if (window.s.delivery && !deliveryReview.opened) deliveryReview.open()
        }
    }
    Timer { id: toastTimer; interval: 5500; onTriggered: window.toast = "" }

    Shortcut { sequences: [StandardKey.Open]; onActivated: { pendingFileAction = "import"; openFile.open() } }
    Shortcut { sequence: "Ctrl+Shift+R"; onActivated: { page = "recording"; recorderApp.refresh_devices() } }

    onClosing: function(close) {
        if (active) {
            close.accepted = false
            closeRecording.open()
        }
    }

    component ActionButton: Button {
        id: action
        implicitHeight: 34
        leftPadding: 12
        rightPadding: 12
        background: Rectangle {
            radius: 7
            color: action.highlighted ? (action.down ? "#11594f" : "#146c61")
                : action.hovered ? (window.dark ? "#344654" : "#edf4f6") : window.panel
            border.color: action.activeFocus ? window.accent : action.highlighted ? color : window.border
        }
        contentItem: Label {
            text: action.text
            color: !action.enabled ? window.muted : action.highlighted ? "#ffffff" : window.ink
            opacity: action.enabled ? 1 : 0.65
            verticalAlignment: Text.AlignVCenter
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
        }
    }
    component FormField: TextField {
        id: fieldControl
        implicitHeight: 34
        selectByMouse: true
        leftPadding: 9
        rightPadding: 9
        background: Rectangle {
            radius: 7
            color: window.panel
            border.color: fieldControl.activeFocus ? window.accent : window.border
        }
    }
    component Heading: Label {
        color: window.ink
        font.pixelSize: 28
        font.weight: Font.DemiBold
        wrapMode: Text.WordWrap
    }
    component Copy: Label {
        color: window.muted
        font.pixelSize: 13
        wrapMode: Text.WordWrap
    }
    component Card: Rectangle {
        color: window.panel
        border.color: window.border
        radius: 12
    }
    component Meter: Item {
        id: meter
        property string label
        property var info: ({})
        implicitHeight: 70
        ColumnLayout {
            anchors.fill: parent
            RowLayout {
                Layout.fillWidth: true
                Label { text: meter.label; font.weight: Font.DemiBold }
                Item { Layout.fillWidth: true }
                Copy {
                    text: meter.info.clipping ? window.t("Clipping", "Écrêtage")
                         : meter.info.present ? window.t("Signal present", "Signal présent")
                         : window.t("Waiting for signal", "En attente du signal")
                    color: meter.info.clipping ? "#c03542" : window.muted
                }
            }
            Canvas {
                id: waveform
                Layout.fillWidth: true
                Layout.preferredHeight: 28
                property var values: meter.info.waveform || []
                onValuesChanged: requestPaint()
                onWidthChanged: requestPaint()
                onPaint: {
                    const ctx = getContext("2d")
                    ctx.clearRect(0, 0, width, height)
                    ctx.strokeStyle = window.border
                    ctx.beginPath()
                    ctx.moveTo(0, height / 2)
                    ctx.lineTo(width, height / 2)
                    ctx.stroke()
                    if (!values.length) return
                    ctx.strokeStyle = window.accent
                    ctx.beginPath()
                    const step = width / values.length
                    for (let i = 0; i < values.length; ++i) {
                        const sample = Math.abs(Number(values[i])) * height / 2
                        ctx.moveTo(i * step, height / 2 - sample)
                        ctx.lineTo(i * step, height / 2 + sample)
                    }
                    ctx.stroke()
                }
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 9
                radius: 4
                color: window.border
                Rectangle {
                    width: Math.min(1, Math.max(0, meter.info.peak || 0)) * parent.width
                    height: parent.height
                    radius: 4
                    color: meter.info.clipping ? "#d94550" : window.accent
                }
            }
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0
        Rectangle {
            Layout.preferredWidth: 216
            Layout.fillHeight: true
            color: window.rail

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 18
                spacing: 12
                RowLayout {
                    spacing: 10
                    Rectangle {
                        width: 34; height: 34; radius: 10
                        color: "#77dfc1"
                        Row {
                            anchors.centerIn: parent
                            spacing: 3
                            Repeater {
                                model: [8, 16, 12, 6]
                                Rectangle { required property int modelData; width: 3; height: modelData; radius: 1; color: "#16373a"; anchors.verticalCenter: parent.verticalCenter }
                            }
                        }
                    }
                    Label { text: "Meeting Recorder"; color: "#ffffff"; font.pixelSize: 16; font.weight: Font.DemiBold }
                }
                Item { Layout.preferredHeight: 13 }
                Repeater {
                    model: [
                        {id: "library", title: t("Library", "Bibliothèque")},
                        {id: "recording", title: t("Recording", "Enregistrement")},
                        {id: "prompts", title: t("Saved prompts", "Instructions enregistrées")},
                        {id: "queue", title: t("Processing queue", "File de traitement")},
                        {id: "settings", title: t("Settings", "Réglages")}
                    ]
                    ActionButton {
                        required property var modelData
                        text: modelData.title
                        Layout.fillWidth: true
                        leftPadding: 12
                        onClicked: {
                            window.page = modelData.id
                            if (window.page === "recording") recorderApp.refresh_devices()
                        }
                        background: Rectangle {
                            radius: 8
                            color: window.page === modelData.id ? "#284958" : parent.hovered ? "#203d49" : "transparent"
                            border.width: parent.activeFocus ? 1 : 0
                            border.color: "#77dfc1"
                        }
                        contentItem: Label {
                            text: parent.text
                            color: window.page === modelData.id ? "#e6fff7" : "#d0dfe6"
                            font.weight: window.page === modelData.id ? Font.DemiBold : Font.Normal
                            verticalAlignment: Text.AlignVCenter
                            elide: Text.ElideRight
                        }
                    }
                }
                Item { Layout.fillHeight: true }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 8
                    Rectangle { width: 8; height: 8; radius: 4; color: window.active ? "#ff656d" : "#77dfc1" }
                    Label {
                        text: window.active ? t("Recording", "En cours") + "  " + clock(s.recording.elapsed_ms)
                              : s.preferences.offline ? t("Offline", "Hors ligne") : t("Network enabled", "Réseau autorisé")
                        color: "#d0dfe6"
                    }
                }
            }
        }
        ColumnLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 0
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 68
                color: window.panel
                Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1; color: window.border }
                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 25
                    anchors.rightMargin: 25
                    Label {
                        text: ({library: t("Meeting library", "Bibliothèque"), recording: t("Recording", "Enregistrement"),
                                prompts: t("Saved prompts", "Instructions enregistrées"), queue: t("Processing queue", "File de traitement"),
                                settings: t("Settings", "Réglages")})[window.page]
                        color: window.ink
                        font.pixelSize: 20
                        font.weight: Font.DemiBold
                    }
                    Item { Layout.fillWidth: true }
                    BusyIndicator { running: !!s.busy; visible: running; Layout.preferredWidth: 30; Layout.preferredHeight: 30 }
                    ActionButton {
                        text: t("Import media", "Importer un média")
                        enabled: !s.busy
                        onClicked: { pendingFileAction = "import"; openFile.open() }
                    }
                    ActionButton {
                        text: window.active ? t("View recording", "Voir l’enregistrement") : t("New recording", "Nouvel enregistrement")
                        highlighted: true
                        onClicked: { window.page = "recording"; recorderApp.refresh_devices() }
                    }
                }
            }
            Loader {
                Layout.fillWidth: true
                Layout.fillHeight: true
                sourceComponent: ({library: libraryPage, recording: recordingPage, prompts: promptsPage,
                                   queue: queuePage, settings: settingsPage})[window.page]
            }
            Rectangle {
                visible: window.toast.length > 0
                color: window.dark ? "#2c413c" : "#e4f5ef"
                Layout.fillWidth: true
                Layout.preferredHeight: visible ? Math.max(42, notice.implicitHeight + 16) : 0
                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 20
                    anchors.rightMargin: 12
                    Label { id: notice; Layout.fillWidth: true; wrapMode: Text.WordWrap; text: window.toast; color: window.ink }
                    ToolButton { text: "×"; Accessible.name: t("Dismiss message", "Fermer le message"); onClicked: window.toast = "" }
                }
            }
        }
    }

    Component {
        id: libraryPage
        RowLayout {
            spacing: 0
            ColumnLayout {
                Layout.minimumWidth: 252
                Layout.maximumWidth: 302
                Layout.preferredWidth: 286
                Layout.fillHeight: true
                Layout.margins: 18
                spacing: 10
                FormField {
                    id: searchField
                    Layout.fillWidth: true
                    placeholderText: t("Search transcripts", "Rechercher dans les transcriptions")
                    onAccepted: searchButton.clicked()
                    onTextChanged: if (!text) recorderApp.search("", "bm25", false, "none", false)
                }
                RowLayout {
                    ComboBox { id: searchMode; Layout.fillWidth: true; model: ["Hybrid", "BM25", "Vector", "Reranked"] }
                    ActionButton {
                        id: searchButton
                        text: t("Search", "Chercher")
                        onClicked: {
                            let mode = searchMode.currentText.toLowerCase()
                            let provider = s.preferences.embedding_provider
                            if (mode !== "bm25" && (provider === "openai" || provider === "remote"))
                                authorize(provider, function(ok) { recorderApp.search(searchField.text, mode, searchScope.checked, rerank.currentText, ok) })
                            else if (mode === "reranked" && ["openai", "remote"].includes(rerank.currentText))
                                authorize(rerank.currentText, function(ok) { recorderApp.search(searchField.text, mode, searchScope.checked, rerank.currentText, ok) })
                            else
                                recorderApp.search(searchField.text, mode, searchScope.checked, rerank.currentText, false)
                        }
                    }
                }
                ComboBox { id: rerank; visible: searchMode.currentText === "Reranked"; Layout.fillWidth: true; model: ["llama.cpp", "openai", "remote"] }
                CheckBox { id: searchScope; text: t("Selected meeting only", "Réunion sélectionnée seulement"); visible: !!s.selected.id }
                Label { font.weight: Font.DemiBold; text: searchField.text ? t("Search results", "Résultats") : t("Meetings", "Réunions") }
                ListView {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    spacing: 4
                    model: searchField.text ? s.hits : s.meetings
                    ScrollBar.vertical: ScrollBar {}
                    delegate: ItemDelegate {
                        required property var modelData
                        width: ListView.view.width
                        highlighted: modelData.id === s.selected.id
                        text: modelData.title || ((modelData.meeting_title ? modelData.meeting_title + "  ·  " : "") + (modelData.text || ""))
                        background: Rectangle {
                            radius: 7
                            color: parent.highlighted ? (window.dark ? "#294c4c" : "#daf0ea")
                                  : parent.hovered ? (window.dark ? "#2a3845" : "#e9eff3") : window.panel
                            border.color: parent.activeFocus ? window.accent : "transparent"
                        }
                        contentItem: Label { text: parent.text; color: window.ink; wrapMode: Text.WordWrap; maximumLineCount: 3; elide: Text.ElideRight }
                        onClicked: {
                            if (searchField.text)
                                recorderApp.open_hit(modelData.meeting_id || "", modelData.revision_id || "", modelData.start_ms || 0)
                            else selectMeeting(modelData.id)
                        }
                    }
                }
                Copy {
                    visible: !s.meetings.length && !searchField.text
                    Layout.fillWidth: true
                    text: t("Record a meeting or import an audio file.", "Enregistrez une réunion ou importez un fichier audio.")
                }
            }
            Rectangle { Layout.preferredWidth: 1; Layout.fillHeight: true; color: window.border }
            Loader {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 22
                sourceComponent: s.selected.id ? meetingDetail : emptyMeeting
            }
        }
    }

    Component {
        id: emptyMeeting
        Item {
            ColumnLayout {
                anchors.centerIn: parent
                width: Math.min(360, parent.width - 60)
                spacing: 12
                Heading {
                    Layout.fillWidth: true
                    text: t("Your meeting workspace", "Votre espace de réunion")
                    horizontalAlignment: Text.AlignHCenter
                }
                Copy {
                    Layout.fillWidth: true
                    text: t("Select a meeting to open its recording, transcript, and notes.",
                            "Sélectionnez une réunion pour ouvrir son enregistrement, sa transcription et ses notes.")
                    horizontalAlignment: Text.AlignHCenter
                }
                ActionButton {
                    Layout.alignment: Qt.AlignHCenter
                    text: t("Start a recording", "Démarrer un enregistrement")
                    highlighted: true
                    onClicked: { window.page = "recording"; recorderApp.refresh_devices() }
                }
            }
        }
    }

    Component {
        id: meetingDetail
        ColumnLayout {
            anchors.margins: 22
            spacing: 12
            RowLayout {
                Layout.fillWidth: true
                Heading { Layout.fillWidth: true; text: s.selected.title || "" }
                ActionButton { text: t("Rename", "Renommer"); onClicked: renameDialog.open() }
                ActionButton {
                    text: t("Actions", "Actions")
                    onClicked: actions.open()
                    Menu {
                        id: actions
                        MenuItem { text: t("Export audio", "Exporter l’audio"); onTriggered: contentExport("audio") }
                        MenuItem { text: t("Export transcript", "Exporter la transcription"); enabled: !!s.revision; onTriggered: contentExport("transcript") }
                        MenuItem { text: t("Send notes or create task", "Envoyer les notes ou créer une tâche"); enabled: s.results.length > 0; onTriggered: sharingDialog.open() }
                        MenuSeparator {}
                        MenuItem { text: t("Identify speaker turns", "Identifier les tours de parole"); enabled: !!s.revision && !s.selected.audio_deleted; onTriggered: recorderApp.diarize(s.revision) }
                        MenuItem { text: t("Delete audio", "Supprimer l’audio"); onTriggered: { pendingDelete = "audio"; deleteDialog.open() } }
                        MenuItem { text: t("Delete meeting", "Supprimer la réunion"); onTriggered: { pendingDelete = "meeting"; deleteDialog.open() } }
                    }
                }
            }
            Card {
                Layout.fillWidth: true
                Layout.preferredHeight: 64
                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 12
                    ActionButton { enabled: !s.selected.audio_deleted; text: s.playback.playing ? t("Pause", "Pause") : t("Play", "Lire"); onClicked: recorderApp.playback_toggle() }
                    Copy { text: clock(s.playback.position) }
                    Slider {
                        Layout.fillWidth: true
                        to: Math.max(1, s.playback.duration || 0)
                        value: s.playback.position || 0
                        onMoved: recorderApp.seek(Math.round(value))
                        Accessible.name: t("Playback position", "Position de lecture")
                    }
                    Copy { text: clock(s.playback.duration) }
                    Slider { Layout.preferredWidth: 70; from: 0; to: 1; value: 1; onMoved: recorderApp.volume(value); Accessible.name: t("Playback volume", "Volume de lecture") }
                    ActionButton { enabled: !s.selected.audio_deleted; text: s.revisions.length ? t("Retranscribe", "Retranscrire") : t("Transcribe", "Transcrire"); onClicked: transcribeDialog.open() }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                TabBar {
                    id: meetingTabs
                    Layout.preferredWidth: 360
                    currentIndex: ["transcript", "notes", "ask", "slides"].indexOf(window.detail)
                    onCurrentIndexChanged: if (currentIndex >= 0) window.detail = ["transcript", "notes", "ask", "slides"][currentIndex]
                    TabButton { text: t("Transcript", "Transcription") }
                    TabButton { text: t("Notes", "Notes") }
                    TabButton { text: t("Ask", "Questions") }
                    TabButton { text: t("Slides", "Diapositives") }
                }
                Item { Layout.fillWidth: true }
                ComboBox {
                    id: revisions
                    Layout.preferredWidth: 190
                    visible: model.length > 0
                    textRole: "label"
                    valueRole: "id"
                    model: s.revisions.map(function(r, i) { return { id: r.id, label: (i + 1) + " · " + (r.kind || "") + " · " + (r.model || "") } })
                    currentIndex: Math.max(0, model.findIndex(function(r) { return r.id === s.revision }))
                    onActivated: recorderApp.select_revision(currentValue)
                    Accessible.name: t("Transcript revision", "Révision de la transcription")
                }
            }
            Loader {
                Layout.fillWidth: true
                Layout.fillHeight: true
                sourceComponent: window.detail === "transcript" ? transcriptPane : window.detail === "slides" ? slidesPane : notesPane
            }
        }
    }

    Component {
        id: transcriptPane
        ListView {
            clip: true
            spacing: 8
            model: s.segments
            ScrollBar.vertical: ScrollBar {}
            header: Copy {
                width: ListView.view.width
                visible: !s.segments.length
                text: t("Transcribe the original audio to add timestamped text here.",
                        "Transcrivez l’audio original pour afficher le texte horodaté.")
            }
            delegate: Card {
                id: segmentCard
                required property var modelData
                width: ListView.view.width - 9
                implicitHeight: segmentRow.implicitHeight + 20
                height: implicitHeight
                RowLayout {
                    id: segmentRow
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.margins: 10
                    anchors.verticalCenter: parent.verticalCenter
                    ActionButton { text: clock(segmentCard.modelData.start_ms); onClicked: recorderApp.seek(segmentCard.modelData.start_ms) }
                    ColumnLayout {
                        Layout.fillWidth: true
                        Copy { text: segmentCard.modelData.speaker || segmentCard.modelData.track || "" }
                        Label { Layout.fillWidth: true; text: segmentCard.modelData.text; wrapMode: Text.WordWrap }
                    }
                    ActionButton { text: t("Edit", "Modifier"); onClicked: { pendingSegment = segmentCard.modelData; segmentDialog.open() } }
                }
            }
        }
    }

    Component {
        id: slidesPane
        ListView {
            clip: true; spacing: 12
            model: s.slides
            ScrollBar.vertical: ScrollBar {}
            header: Copy {
                text: t("No slides captured for this meeting.", "Aucune diapositive capturée pour cette réunion.")
                visible: !s.slides.length
            }
            delegate: Card {
                id: slideCard
                required property var modelData
                width: ListView.view.width - 10
                height: slideLayout.implicitHeight + 24
                ColumnLayout {
                    id: slideLayout
                    anchors.top: parent.top; anchors.left: parent.left; anchors.right: parent.right
                    anchors.margins: 12
                    RowLayout {
                        Layout.fillWidth: true
                        ActionButton { text: clock(slideCard.modelData.at_ms); onClicked: recorderApp.seek(slideCard.modelData.at_ms) }
                        Item { Layout.fillWidth: true }
                        ActionButton { text: t("Recognize text", "Reconnaître le texte"); enabled: !s.busy; onClicked: recorderApp.recognize_slide(slideCard.modelData.path) }
                    }
                    Image {
                        Layout.fillWidth: true; Layout.preferredHeight: 240
                        source: slideCard.modelData.url
                        fillMode: Image.PreserveAspectFit
                        asynchronous: true
                        sourceSize.width: 950
                    }
                    Copy { Layout.fillWidth: true; visible: !!text; text: slideCard.modelData.text || "" }
                }
            }
        }
    }

    Component {
        id: notesPane
        ColumnLayout {
            RowLayout {
                Layout.fillWidth: true
                ComboBox {
                    id: chosenPrompt
                    Layout.fillWidth: true
                    textRole: "name"
                    valueRole: "id"
                    model: s.prompts
                    Accessible.name: t("Choose prompt", "Choisir les instructions")
                }
                ActionButton { text: t("New prompt", "Nouvelles instructions"); onClicked: promptEditor(null) }
                ActionButton { text: t("Edit prompt", "Modifier"); enabled: chosenPrompt.currentIndex >= 0; onClicked: promptEditor(s.prompts[chosenPrompt.currentIndex]) }
                ComboBox { id: notesProvider; model: ["openai", "llama.cpp", "remote"]; Accessible.name: t("AI provider", "Fournisseur IA") }
                ActionButton {
                    text: window.detail === "ask" ? t("Ask", "Interroger") : t("Generate notes", "Générer les notes")
                    highlighted: true
                    enabled: !!s.revision && chosenPrompt.currentIndex >= 0 && (window.detail !== "ask" || question.text.trim())
                    onClicked: {
                        const provider = notesProvider.currentText
                        const prompt = chosenPrompt.currentValue
                        const text = window.detail === "ask" ? question.text : ""
                        authorize(provider, function(ok) {
                            recorderApp.analyze(provider, provider === "openai" ? s.preferences.analysis_model : s.processing.notes_model, prompt, text, ok)
                        })
                    }
                }
            }
            FormField {
                id: question
                Layout.fillWidth: true
                visible: window.detail === "ask"
                placeholderText: t("Question about this transcript", "Question sur cette transcription")
            }
            ListView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 10
                clip: true
                model: s.results.filter(function(result) { return window.detail === "ask" ? !!result.question : !result.question })
                ScrollBar.vertical: ScrollBar {}
                delegate: Card {
                    id: resultCard
                    required property var modelData
                    width: ListView.view.width - 10
                    implicitHeight: resultBody.implicitHeight + 24
                    height: implicitHeight
                    ColumnLayout {
                        id: resultBody
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        anchors.margins: 12
                        RowLayout {
                            Label {
                                Layout.fillWidth: true
                                wrapMode: Text.WordWrap
                                font.weight: Font.DemiBold
                                text: resultCard.modelData.question || (resultCard.modelData.prompt && resultCard.modelData.prompt.name) || t("Generated notes", "Notes générées")
                            }
                            ActionButton { text: t("Speak", "Lire à voix haute"); onClicked: recorderApp.speak_result(resultCard.modelData.id) }
                            ActionButton { text: t("Export", "Exporter"); onClicked: contentExport("notes", resultCard.modelData.id) }
                        }
                        TextEdit {
                            Layout.fillWidth: true
                            text: resultCard.modelData.display
                            textFormat: TextEdit.PlainText
                            color: window.ink
                            wrapMode: TextEdit.WordWrap
                            readOnly: true
                            selectByMouse: true
                        }
                    }
                }
            }
        }
    }

    Component {
        id: recordingPage
        ScrollView {
            contentWidth: availableWidth
            ColumnLayout {
                width: parent.width - 52
                x: 26
                spacing: 16
                Item { Layout.preferredHeight: 10 }
                Heading { text: window.active ? clock(s.recording.elapsed_ms) : t("Record a meeting", "Enregistrer une réunion") }
                Copy {
                    Layout.fillWidth: true
                    text: t("Use both sources for a call, a microphone for in-person audio, or system audio alone.",
                            "Utilisez les deux sources pour un appel, un microphone pour une réunion en personne ou l’audio système seul.")
                }
                Card {
                    Layout.fillWidth: true
                    Layout.preferredHeight: setup.implicitHeight + 32
                    ColumnLayout {
                        id: setup
                        anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top
                        anchors.margins: 16
                        spacing: 10
                        FormField {
                            id: meetingTitle
                            objectName: "meetingTitle"
                            Layout.fillWidth: true
                            placeholderText: t("Meeting title", "Titre de la réunion")
                            Accessible.name: placeholderText
                            enabled: !window.active
                            Component.onCompleted: if (enabled) forceActiveFocus()
                        }
                        RowLayout {
                            CheckBox {
                                id: includeMic
                                Layout.preferredWidth: 150
                                text: t("Microphone", "Microphone")
                                checked: window.microphoneEnabled
                                enabled: !window.active
                                onToggled: window.microphoneEnabled = checked
                            }
                            ComboBox {
                                id: micPicker
                                objectName: "microphoneSource"
                                Layout.fillWidth: true
                                textRole: "name"
                                valueRole: "id"
                                enabled: !window.active && includeMic.checked
                                Accessible.name: t("Microphone device", "Périphérique microphone")
                                model: sourceChoices(s.devices.microphones, "default",
                                    t("Default input device", "Périphérique d’entrée par défaut"), window.microphoneDevice)
                                currentIndex: model.findIndex(function(device) { return device.id === window.microphoneDevice })
                                onActivated: window.microphoneDevice = currentValue
                            }
                        }
                        RowLayout {
                            CheckBox {
                                id: includeSystem
                                Layout.preferredWidth: 150
                                text: t("System audio", "Audio système")
                                checked: window.systemEnabled
                                enabled: !window.active
                                onToggled: window.systemEnabled = checked
                            }
                            ComboBox {
                                id: systemPicker
                                objectName: "systemSource"
                                Layout.fillWidth: true
                                textRole: "name"
                                valueRole: "id"
                                enabled: !window.active && includeSystem.checked
                                Accessible.name: t("System audio source", "Source audio système")
                                model: sourceChoices(s.devices.system, "all",
                                    t("Default system audio", "Audio système par défaut"), window.systemSource)
                                currentIndex: model.findIndex(function(device) { return device.id === window.systemSource })
                                onActivated: window.systemSource = currentValue
                            }
                        }
                        Copy { Layout.fillWidth: true; visible: !!s.devices.error; text: s.devices.error || "" }
                        CheckBox {
                            id: permission
                            objectName: "recordingConsent"
                            enabled: !window.active
                            text: t("I have permission to record this meeting.", "J’ai l’autorisation d’enregistrer cette réunion.")
                        }
                        RowLayout {
                            ActionButton { text: t("Refresh sources", "Actualiser les sources"); enabled: !window.active; onClicked: recorderApp.refresh_devices() }
                            ActionButton {
                                visible: window.active
                                text: s.slidesActive ? t("Stop capturing slides", "Arrêter la capture des diapositives") : t("Capture slides", "Capturer les diapositives")
                                onClicked: {
                                    if (s.slidesActive) recorderApp.stop_slides()
                                    else { recorderApp.refresh_slide_sources(); slideDialog.open() }
                                }
                            }
                            Item { Layout.fillWidth: true }
                            ActionButton {
                                objectName: "beginRecording"
                                visible: !window.active
                                highlighted: true
                                enabled: permission.checked && (includeMic.checked || includeSystem.checked) &&
                                    (!includeMic.checked || (micPicker.model[micPicker.currentIndex] || {}).available) &&
                                    (!includeSystem.checked || (systemPicker.model[systemPicker.currentIndex] || {}).available)
                                text: t("Start recording", "Démarrer")
                                onClicked: recorderApp.start_recording(
                                    meetingTitle.text,
                                    includeMic.checked ? window.microphoneDevice : "off",
                                    includeSystem.checked ? window.systemSource : "off",
                                    permission.checked
                                )
                            }
                            ActionButton {
                                visible: window.active
                                text: s.recording.state === "paused" ? t("Resume", "Reprendre") : t("Pause", "Pause")
                                onClicked: recorderApp.recording_action(s.recording.state === "paused" ? "resume" : "pause")
                            }
                            ActionButton {
                                visible: window.active
                                highlighted: true
                                text: t("Stop and save", "Arrêter et enregistrer")
                                onClicked: recorderApp.recording_action("stop")
                            }
                        }
                    }
                }
                Card {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 198
                    ColumnLayout {
                        anchors.fill: parent; anchors.margins: 16
                        Meter { Layout.fillWidth: true; Layout.preferredHeight: 64; label: t("Microphone", "Microphone"); info: (s.recording.levels || {}).mic || {}; visible: window.active ? !!s.recording.levels.mic : includeMic.checked }
                        Meter { Layout.fillWidth: true; Layout.preferredHeight: 64; label: t("System audio", "Audio système"); info: (s.recording.levels || {}).system || {}; visible: window.active ? !!s.recording.levels.system : includeSystem.checked }
                        Copy { Layout.fillWidth: true; text: s.recording.error || s.recording.state }
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    visible: window.active || s.live.segments.length > 0
                    Label { text: t("Buffered live transcription", "Transcription en direct par segments"); font.weight: Font.DemiBold }
                    Item { Layout.fillWidth: true }
                    ActionButton {
                        visible: window.active
                        text: ["running", "finishing"].includes(s.live.state) ? t("Stop live transcription", "Arrêter la transcription en direct")
                            : t("Start with OpenAI", "Démarrer avec OpenAI")
                        onClicked: {
                            if (["running", "finishing"].includes(s.live.state)) recorderApp.cancel_live()
                            else authorize("openai", function(ok) { recorderApp.live_transcription(ok) })
                        }
                    }
                }
                Copy { Layout.fillWidth: true; text: s.live.error || ""; visible: !!text }
                Repeater {
                    model: s.live.segments.slice(-12)
                    Copy {
                        required property var modelData
                        Layout.fillWidth: true
                        text: clock(modelData.start_ms) + "  ·  " + modelData.track + "	" + modelData.text
                    }
                }
            }
        }
    }

    Component {
        id: promptsPage
        ColumnLayout {
            anchors.margins: 22
            RowLayout {
                Heading { Layout.fillWidth: true; text: t("Saved prompts", "Instructions enregistrées") }
                ActionButton { highlighted: true; text: t("New prompt", "Nouvelles instructions"); onClicked: promptEditor(null) }
            }
            ListView {
                Layout.fillWidth: true; Layout.fillHeight: true; clip: true; spacing: 8
                model: s.prompts
                ScrollBar.vertical: ScrollBar {}
                delegate: Card {
                    id: promptCard
                    required property var modelData
                    width: ListView.view.width - 10
                    height: 80
                    RowLayout {
                        anchors.fill: parent; anchors.margins: 12
                        ColumnLayout {
                            Layout.fillWidth: true
                            Label { text: promptCard.modelData.name; font.weight: Font.DemiBold }
                            Copy { Layout.fillWidth: true; text: promptCard.modelData.instructions; maximumLineCount: 2; elide: Text.ElideRight }
                        }
                        ActionButton { text: t("Edit", "Modifier"); onClicked: promptEditor(promptCard.modelData) }
                        ActionButton { text: t("Duplicate", "Dupliquer"); onClicked: promptEditor(Object.assign({}, promptCard.modelData, {id: "", name: promptCard.modelData.name + " (" + t("copy", "copie") + ")"})) }
                        ActionButton { text: t("Delete", "Supprimer"); onClicked: recorderApp.delete_prompt(promptCard.modelData.id) }
                    }
                }
            }
        }
    }

    Component {
        id: queuePage
        ColumnLayout {
            anchors.margins: 22
            Heading { text: t("Processing queue", "File de traitement") }
            ListView {
                Layout.fillWidth: true; Layout.fillHeight: true; clip: true; spacing: 8
                model: s.jobs
                ScrollBar.vertical: ScrollBar {}
                header: Copy { visible: !s.jobs.length; text: t("No queued jobs.", "Aucune tâche en attente.") }
                delegate: Card {
                    id: jobCard
                    required property var modelData
                    width: ListView.view.width - 10
                    height: Math.max(64, taskRow.implicitHeight + 20)
                    RowLayout {
                        id: taskRow
                        anchors.left: parent.left; anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter; anchors.margins: 12
                        ColumnLayout {
                            Layout.fillWidth: true
                            Label { font.weight: Font.DemiBold; text: jobCard.modelData.kind + " · " + jobCard.modelData.status }
                            Copy { text: jobCard.modelData.error || ""; Layout.fillWidth: true; visible: !!text }
                        }
                        ActionButton {
                            text: t("Cancel", "Annuler")
                            visible: ["queued", "running"].includes(jobCard.modelData.status)
                            onClicked: recorderApp.queue_action("cancel", jobCard.modelData.id)
                        }
                        ActionButton {
                            text: t("Retry", "Réessayer")
                            visible: ["failed", "cancelled"].includes(jobCard.modelData.status)
                            onClicked: recorderApp.queue_action("retry", jobCard.modelData.id)
                        }
                    }
                }
            }
        }
    }

    Component {
        id: settingsPage
        ScrollView {
            contentWidth: availableWidth
            ColumnLayout {
                width: parent.width - 52
                x: 26
                spacing: 12
                Item { Layout.preferredHeight: 8 }
                Heading { text: t("Preferences", "Préférences") }
                RowLayout {
                    Label { text: t("Interface language", "Langue de l’interface"); Layout.preferredWidth: 155 }
                    ComboBox {
                        model: ["English", "Français"]
                        currentIndex: window.fr ? 1 : 0
                        onActivated: recorderApp.preference("language", currentIndex === 1 ? "fr" : "en")
                    }
                    Label { text: t("Theme", "Thème"); Layout.leftMargin: 18 }
                    ComboBox {
                        model: [t("System", "Système"), t("Light", "Clair"), t("Dark", "Sombre")]
                        currentIndex: ["system", "light", "dark"].indexOf(s.preferences.theme)
                        onActivated: recorderApp.preference("theme", ["system", "light", "dark"][currentIndex])
                    }
                }
                Switch {
                    text: t("Offline mode", "Mode hors ligne")
                    checked: s.preferences.offline
                    onToggled: recorderApp.preference("offline", checked ? "true" : "false")
                }
                Switch {
                    text: t("Suggest recording when an app uses the microphone", "Suggérer l’enregistrement lorsqu’une application utilise le microphone")
                    checked: s.preferences.meeting_detection
                    onToggled: recorderApp.preference("meeting_detection", checked ? "true" : "false")
                }
                Label { font.weight: Font.DemiBold; text: t("AI and search", "IA et recherche") }
                RowLayout {
                    Label { text: t("OpenAI API key", "Clé API OpenAI"); Layout.preferredWidth: 155 }
                    FormField {
                        id: secretField
                        objectName: "openAIKeyField"
                        Layout.fillWidth: true
                        placeholderText: t("Paste or type your key", "Collez ou saisissez votre clé")
                        Accessible.name: t("OpenAI API key", "Clé API OpenAI")
                        echoMode: TextInput.Password
                        onAccepted: saveKey.clicked()
                    }
                    ActionButton {
                        objectName: "pasteOpenAIKey"
                        text: t("Paste", "Coller")
                        onClicked: {
                            secretField.forceActiveFocus()
                            if (secretField.canPaste) {
                                secretField.selectAll()
                                secretField.paste()
                            } else {
                                window.notify(t("Copy your API key first.", "Copiez d’abord votre clé API."), false)
                            }
                        }
                    }
                    ActionButton {
                        id: saveKey
                        objectName: "saveOpenAIKey"
                        text: t("Save key", "Enregistrer la clé")
                        enabled: secretField.length > 0
                        onClicked: {
                            if (enabled && recorderApp.save_openai_key(secretField.text))
                                secretField.clear()
                        }
                    }
                }
                Repeater {
                    model: [
                        {key: "transcription_model", label: t("Transcription model", "Modèle de transcription")},
                        {key: "analysis_model", label: t("Analysis model", "Modèle d’analyse")},
                        {key: "monthly_budget_usd", label: t("Monthly budget (USD)", "Budget mensuel (USD)")},
                        {key: "usd_to_cad", label: t("USD to CAD rate", "Taux USD vers CAD")},
                        {key: "exchange_rate_date", label: t("Exchange rate date", "Date du taux")}
                    ]
                    RowLayout {
                        id: prefRow
                        required property var modelData
                        Layout.fillWidth: true
                        Label { text: prefRow.modelData.label; Layout.preferredWidth: 155 }
                        FormField {
                            Layout.fillWidth: true
                            text: String(s.preferences[prefRow.modelData.key] ?? "")
                            onEditingFinished: if (text !== String(s.preferences[prefRow.modelData.key] ?? "")) recorderApp.preference(prefRow.modelData.key, text)
                        }
                    }
                }
                ActionButton { text: t("Fetch Bank of Canada rate", "Obtenir le taux de la Banque du Canada"); enabled: !s.preferences.offline && !s.busy; onClicked: recorderApp.fetch_exchange_rate() }
                RowLayout {
                    Label { text: t("Embedding provider", "Fournisseur de vecteurs"); Layout.preferredWidth: 155 }
                    ComboBox { id: embedProvider; model: ["llama.cpp", "openai", "remote"]; currentIndex: model.indexOf(s.preferences.embedding_provider); onActivated: recorderApp.preference("embedding_provider", currentText) }
                    ActionButton { text: t("Index transcripts", "Indexer les transcriptions"); onClicked: authorize(embedProvider.currentText, function(ok) { recorderApp.queue_index(ok) }) }
                }
                RowLayout {
                    visible: !!s.selected.id && embedProvider.currentText !== "llama.cpp"
                    ActionButton {
                        text: t("Allow background indexing of selected meeting", "Autoriser l’indexation de la réunion sélectionnée")
                        onClicked: authorize(embedProvider.currentText, function(ok) { if (ok) recorderApp.background_embedding(true) })
                    }
                    ActionButton { text: t("Revoke", "Révoquer"); onClicked: recorderApp.background_embedding(false) }
                }
                Copy {
                    Layout.fillWidth: true
                    text: t("Estimated API use this month", "Utilisation API estimée ce mois") + "  ·  USD " +
                          Number(s.usage.estimated_usd || 0).toFixed(4) +
                          (s.usage.estimated_cad == null ? "" : "  ·  CAD " + Number(s.usage.estimated_cad).toFixed(4))
                }
                GroupBox {
                    Layout.fillWidth: true
                    title: t("Local and self-hosted inference", "Inférence locale et auto-hébergée")
                    ColumnLayout {
                        anchors.fill: parent
                        Repeater {
                            model: [
                                {key: "whisper_executable", label: t("Whisper executable", "Exécutable Whisper")},
                                {key: "whisper_model", label: t("Whisper model file", "Fichier modèle Whisper")},
                                {key: "parakeet_python", label: t("Parakeet Python", "Python Parakeet")},
                                {key: "parakeet_model", label: t("Parakeet snapshot", "Modèle Parakeet")},
                                {key: "diarization_python", label: t("Diarization Python", "Python de diarisation")},
                                {key: "diarization_model", label: t("Diarization snapshot", "Modèle de diarisation")},
                                {key: "llama_notes_url", label: t("Local notes URL", "URL locale des notes")},
                                {key: "notes_model", label: t("Local/remote notes model", "Modèle de notes local ou distant")},
                                {key: "llama_embedding_url", label: t("Local embeddings URL", "URL locale des vecteurs")},
                                {key: "llama_rerank_url", label: t("Local reranking URL", "URL locale du reclassement")},
                                {key: "embedding_model", label: t("Embedding model ID", "Identifiant du modèle vectoriel")},
                                {key: "embedding_revision", label: t("Embedding revision", "Révision du modèle vectoriel")},
                                {key: "embedding_dimensions", label: t("Embedding dimensions", "Dimensions des vecteurs")},
                                {key: "remote_url", label: t("Remote HTTPS URL", "URL HTTPS distante")}
                            ]
                            RowLayout {
                                id: procRow
                                required property var modelData
                                Layout.fillWidth: true
                                Label { text: procRow.modelData.label; Layout.preferredWidth: 155 }
                                FormField {
                                    Layout.fillWidth: true
                                    text: String(s.processing[procRow.modelData.key] ?? "")
                                    onEditingFinished: if (text !== String(s.processing[procRow.modelData.key] ?? "")) recorderApp.processing_preference(procRow.modelData.key, text)
                                }
                            }
                        }
                        RowLayout {
                            Label { text: t("Remote API profile", "Profil d’API distant"); Layout.preferredWidth: 155 }
                            ComboBox {
                                model: ["compatible", "meeting-recorder"]
                                currentIndex: model.indexOf(s.processing.remote_profile)
                                onActivated: recorderApp.processing_preference("remote_profile", currentText)
                            }
                        }
                        RowLayout {
                            Label { text: t("Remote credential", "Clé distante"); Layout.preferredWidth: 155 }
                            FormField { id: remoteToken; Layout.fillWidth: true; echoMode: TextInput.Password }
                            ActionButton {
                                text: t("Save credential", "Enregistrer la clé")
                                enabled: remoteToken.text.length > 0
                                onClicked: { recorderApp.save_remote_key(remoteToken.text); remoteToken.clear() }
                            }
                        }
                    }
                }
                Label { font.weight: Font.DemiBold; text: t("Library transfer", "Transfert de bibliothèque") }
                RowLayout {
                    ActionButton { text: t("Export library", "Exporter la bibliothèque"); enabled: !s.busy; onClicked: transfer("export") }
                    ActionButton { text: t("Merge library", "Fusionner une bibliothèque"); enabled: !s.busy && !window.active; onClicked: transfer("merge") }
                    ActionButton { text: t("Restore library", "Restaurer une bibliothèque"); enabled: !s.busy && !window.active; onClicked: transfer("restore") }
                }
                Label { font.weight: Font.DemiBold; text: t("Integrations", "Intégrations") }
                RowLayout {
                    ComboBox { id: integrationProvider; model: ["notion", "todoist", "webhook", "google", "outlook"] }
                    FormField {
                        id: integrationSecret
                        Layout.fillWidth: true
                        echoMode: TextInput.Password
                        placeholderText: t("Integration access token or webhook signing secret", "Jeton d’accès ou secret de signature")
                    }
                    ActionButton {
                        text: t("Save credential", "Enregistrer la clé")
                        enabled: integrationSecret.text.length > 0
                        onClicked: {
                            recorderApp.integration_key(integrationProvider.currentText, integrationSecret.text)
                            integrationSecret.clear()
                        }
                    }
                    ActionButton {
                        text: t("Read next 7 days", "Lire les 7 prochains jours")
                        visible: ["google", "outlook"].includes(integrationProvider.currentText)
                        onClicked: authorize("remote", function(ok) { if (ok) recorderApp.read_calendar(integrationProvider.currentText) })
                    }
                }
                Repeater {
                    model: s.calendar
                    Copy {
                        required property var modelData
                        Layout.fillWidth: true
                        text: (modelData.start || "") + "  ·  " + (modelData.title || "")
                    }
                }
                Label { font.weight: Font.DemiBold; text: t("Diagnostics", "Diagnostics") }
                Copy { text: s.diagnostics.platform + "  ·  Python " + s.diagnostics.python + "  ·  " + s.diagnostics.version }
                Copy { Layout.fillWidth: true; text: s.diagnostics.data }
                Copy { text: s.diagnostics.ffmpeg ? t("FFmpeg available", "FFmpeg disponible") : t("FFmpeg unavailable", "FFmpeg indisponible") }
                Item { Layout.preferredHeight: 20 }
            }
        }
    }

    FileDialog {
        id: openFile
        title: pendingFileAction === "import" ? t("Import recording", "Importer un enregistrement") : t("Open library archive", "Ouvrir une archive")
        fileMode: FileDialog.OpenFile
        onAccepted: {
            if (pendingFileAction === "import") recorderApp.import_media(selectedFile)
            else recorderApp.transfer_library(selectedFile, pendingFileAction, transferPassword)
            transferPassword = ""
        }
        onRejected: transferPassword = ""
    }
    FileDialog {
        id: saveFile
        title: t("Export", "Exporter")
        fileMode: FileDialog.SaveFile
        onAccepted: {
            if (pendingFileAction === "content") recorderApp.export_content(selectedFile, pendingFileKind, pendingResult)
            else recorderApp.transfer_library(selectedFile, "export", transferPassword)
            transferPassword = ""
        }
    }
    Dialog {
        id: consentDialog
        anchors.centerIn: parent; width: Math.min(460, window.width - 40)
        title: t("Authorize remote processing", "Autoriser le traitement distant")
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Copy {
            text: t("This request can send meeting audio, transcript excerpts, or your query to ",
                    "Cette demande peut transmettre l’audio, des extraits ou votre question à ") + pendingProvider + "."
        }
        onAccepted: { const action = authorizedAction; authorizedAction = null; if (action) action(true) }
        onRejected: authorizedAction = null
    }
    Dialog {
        id: transcribeDialog
        anchors.centerIn: parent; width: Math.min(460, window.width - 40)
        title: t("Transcribe original audio", "Transcrire l’audio original")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        ColumnLayout {
            anchors.fill: parent
            ComboBox { id: transcribeProvider; Layout.fillWidth: true; model: ["openai", "whisper.cpp", "parakeet", "remote"] }
            FormField {
                id: transcriptionModel
                Layout.fillWidth: true
                placeholderText: t("Use configured model", "Utiliser le modèle configuré")
                text: transcribeProvider.currentText === "openai" ? s.preferences.transcription_model : ""
            }
        }
        onAccepted: {
            const provider = transcribeProvider.currentText
            const model = transcriptionModel.text
            authorize(provider, function(ok) { recorderApp.transcribe(provider, model, ok) })
        }
    }
    Dialog {
        id: promptDialog
        anchors.centerIn: parent; width: Math.min(590, window.width - 40)
        modal: true; standardButtons: Dialog.Save | Dialog.Cancel
        title: promptDraft.id ? t("Edit prompt", "Modifier les instructions") : t("New prompt", "Nouvelles instructions")
        onOpened: {
            promptName.text = promptDraft.name || ""
            promptText.text = promptDraft.instructions || ""
            promptHeadings.text = (promptDraft.headings || []).join("\n")
            promptExample.text = promptDraft.example || ""
            promptLanguage.currentIndex = promptDraft.language === "fr" ? 1 : 0
            promptName.forceActiveFocus()
        }
        ColumnLayout {
            anchors.fill: parent; spacing: 9
            FormField { id: promptName; Layout.fillWidth: true; placeholderText: t("Prompt name", "Nom") }
            ScrollView {
                Layout.fillWidth: true; Layout.preferredHeight: 115
                TextArea { id: promptText; placeholderText: t("Instructions for notes or questions", "Instructions pour les notes ou questions"); wrapMode: TextArea.Wrap }
            }
            ScrollView {
                Layout.fillWidth: true; Layout.preferredHeight: 80
                TextArea { id: promptHeadings; placeholderText: t("Optional headings, one per line", "Titres facultatifs, un par ligne"); wrapMode: TextArea.Wrap }
            }
            ScrollView {
                Layout.fillWidth: true; Layout.preferredHeight: 65
                TextArea { id: promptExample; placeholderText: t("Optional example format", "Exemple de format facultatif"); wrapMode: TextArea.Wrap }
            }
            ComboBox { id: promptLanguage; model: ["English", "Français"]; Accessible.name: t("Output language", "Langue du résultat") }
        }
        onAccepted: recorderApp.save_prompt(promptDraft.id || "", promptName.text, promptText.text, promptHeadings.text,
                                            promptLanguage.currentIndex === 1 ? "fr" : "en", promptExample.text)
    }
    Dialog {
        id: segmentDialog
        anchors.centerIn: parent; width: Math.min(520, window.width - 40)
        title: t("Edit transcript segment", "Modifier le segment")
        modal: true; standardButtons: Dialog.Save | Dialog.Cancel
        onOpened: {
            replacementText.text = pendingSegment.text || ""
            speakerText.text = pendingSegment.speaker || ""
            replacementText.forceActiveFocus()
        }
        contentItem: ColumnLayout {
            FormField { id: speakerText; Layout.fillWidth: true; placeholderText: t("Speaker name (optional)", "Nom du locuteur (facultatif)") }
            TextArea { id: replacementText; Layout.fillWidth: true; Layout.preferredHeight: 150; wrapMode: TextArea.Wrap }
        }
        onAccepted: recorderApp.edit_segment(pendingSegment.id, replacementText.text, speakerText.text)
    }
    Dialog {
        id: renameDialog
        anchors.centerIn: parent; width: Math.min(430, window.width - 40)
        title: t("Rename meeting", "Renommer la réunion")
        modal: true; standardButtons: Dialog.Save | Dialog.Cancel
        onOpened: { renameValue.text = s.selected.title || ""; renameValue.selectAll(); renameValue.forceActiveFocus() }
        contentItem: FormField { id: renameValue; onAccepted: renameDialog.accept() }
        onAccepted: recorderApp.rename_meeting(renameValue.text)
    }
    Dialog {
        id: deleteDialog
        anchors.centerIn: parent; width: Math.min(460, window.width - 40)
        title: pendingDelete === "audio" ? t("Delete original audio?", "Supprimer l’audio original?") : t("Delete meeting?", "Supprimer la réunion?")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Copy {
            text: pendingDelete === "audio" ? t("Remove audio from this library. The transcript and notes will remain.",
                                                "Supprimer l’audio de cette bibliothèque. La transcription et les notes seront conservées.")
                  : t("Remove this meeting and its associated files from this library.",
                      "Supprimer cette réunion et ses fichiers de la bibliothèque.")
        }
        onAccepted: recorderApp.remove(pendingDelete)
    }
    Dialog {
        id: transferDialog
        anchors.centerIn: parent; width: Math.min(460, window.width - 40)
        title: t("Library archive", "Archive de bibliothèque")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: archivePassword.clear()
        contentItem: FormField { id: archivePassword; placeholderText: t("Archive password (optional)", "Mot de passe facultatif"); echoMode: TextInput.Password }
        onAccepted: {
            transferPassword = archivePassword.text
            archivePassword.clear()
            if (pendingFileAction === "export") { saveFile.nameFilters = ["Meeting library (*.meetinglibrary)"]; saveFile.open() }
            else openFile.open()
        }
    }
    Dialog {
        id: mergeDialog
        anchors.centerIn: parent; width: Math.min(560, window.width - 40)
        title: t("Review library transfer", "Vérifier le transfert")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Copy { text: s.merge }
        onAccepted: recorderApp.confirm_transfer(true)
        onRejected: recorderApp.confirm_transfer(false)
    }
    Dialog {
        id: slideDialog
        anchors.centerIn: parent; width: Math.min(500, window.width - 40)
        title: t("Capture slides from a screen or window", "Capturer les diapositives d’un écran ou d’une fenêtre")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        ColumnLayout {
            anchors.fill: parent
            ComboBox { id: slideSource; Layout.fillWidth: true; model: s.slideSources; textRole: "label" }
            Copy { Layout.fillWidth: true; text: t("The app saves images when the selected source changes.", "L’application conserve des images lorsque la source sélectionnée change.") }
        }
        onAccepted: {
            const source = s.slideSources[slideSource.currentIndex]
            if (source) recorderApp.capture_slides(source.kind, source.index, true)
        }
    }
    Dialog {
        id: sharingDialog
        anchors.centerIn: parent; width: Math.min(510, window.width - 40)
        title: t("Prepare delivery", "Préparer l’envoi")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        ColumnLayout {
            anchors.fill: parent
            ComboBox { id: deliveryProvider; Layout.fillWidth: true; model: ["notion", "todoist", "webhook"]; onActivated: destination.clear() }
            FormField {
                id: destination
                Layout.fillWidth: true
                placeholderText: deliveryProvider.currentText === "notion" ? t("Notion parent page ID", "Identifiant de la page Notion")
                    : deliveryProvider.currentText === "todoist" ? t("Todoist project ID (optional)", "Identifiant du projet Todoist (facultatif)")
                    : "HTTPS webhook URL"
            }
            FormField { id: taskContent; Layout.fillWidth: true; visible: deliveryProvider.currentText === "todoist"; placeholderText: t("Task text", "Texte de la tâche") }
            FormField { id: taskDue; Layout.fillWidth: true; visible: taskContent.visible; placeholderText: t("Due date (YYYY-MM-DD, optional)", "Échéance (AAAA-MM-JJ, facultative)") }
        }
        onAccepted: recorderApp.stage_delivery(deliveryProvider.currentText, destination.text, taskContent.text, taskDue.text)
    }
    Dialog {
        id: deliveryReview
        anchors.centerIn: parent; width: Math.min(600, window.width - 40)
        title: t("Confirm external delivery", "Confirmer l’envoi externe")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: ScrollView {
            implicitHeight: 270
            TextArea { text: s.delivery; readOnly: true; wrapMode: TextArea.Wrap; textFormat: TextEdit.PlainText }
        }
        onAccepted: recorderApp.confirm_delivery(true)
        onRejected: recorderApp.confirm_delivery(false)
    }
    Dialog {
        id: closeRecording
        anchors.centerIn: parent; width: Math.min(460, window.width - 40)
        title: t("Stop recording and close?", "Arrêter et fermer?")
        modal: true; standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Copy { text: t("The recorded tracks will be saved in the library.", "Les pistes seront conservées dans la bibliothèque.") }
        onAccepted: { recorderApp.recording_action("stop"); if (!window.active) window.close() }
    }
}
