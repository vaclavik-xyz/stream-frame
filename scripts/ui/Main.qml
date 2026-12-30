// The window of the installer and of the icon. It only draws: what to show comes from scripts/window.py, which it asks
// over loopback, and what is pressed goes back there. Nothing but QtQuick, which every Plasma desktop has.
import QtQuick
import QtQuick.Window

Window {
    id: win
    required property string backend             // http://127.0.0.1:<port>/<secret>
    property var view: ({ screen: "", on: true })
    property string shown: ""                    // the same as text, to leave a window alone that has not changed
    property string pressed: ""                  // the action that is on its way

    readonly property color ink: "#0B1220"
    readonly property color deep: "#101A2D"
    readonly property color line: "#26344F"
    readonly property color text: "#E8EEF7"
    readonly property color muted: "#9BA9C0"
    readonly property color sky: "#39D0FF"
    readonly property color warm: "#FFB4A8"

    width: 940; height: 560; minimumWidth: 700; minimumHeight: 480
    visible: true
    title: "Stream Frame"
    color: ink

    function ask(what, then) {
        const request = new XMLHttpRequest();
        request.onreadystatechange = () => {
            if (request.readyState !== XMLHttpRequest.DONE) return;
            if (request.status === 200) then(JSON.parse(request.responseText));
            else if (request.status === 0) Qt.quit();                       // the program behind it is gone
        };
        request.open(what === "view" ? "GET" : "POST", backend + "/" + what);
        request.send();
    }
    function show(next) {
        if (next.quit) { Qt.quit(); return; }
        const said = JSON.stringify(next);
        if (said === shown) return;
        shown = said;
        const other = JSON.stringify(next.buttons) !== JSON.stringify(view.buttons);
        view = next;
        if (other && rows.count) rows.itemAt(0).forceActiveFocus();       // other buttons: the keyboard starts at the first
    }
    function press(action) {
        if (pressed || !action) return;
        pressed = action;
        ask(action, (next) => { pressed = ""; show(next); });
    }
    onClosing: (close) => { if (view.screen === "working") close.accepted = false; else ask("close", () => {}); }

    Timer { interval: 400; running: true; repeat: true; triggeredOnStart: true; onTriggered: if (!win.pressed) win.ask("view", win.show) }

    component Push: Rectangle {
        id: push
        property string label
        property string action
        property bool strong: false
        property bool quiet: false
        readonly property bool waiting: win.pressed === action && action !== ""
        visible: action !== ""
        width: Math.max(quiet ? 0 : 148, words.implicitWidth + (quiet ? 24 : 52)); height: 56; radius: height / 2
        color: strong ? (area.containsMouse ? "#7CE1FF" : win.sky) : quiet ? "transparent" : area.containsMouse ? "#22304B" : "#18233A"
        border.width: strong || quiet ? 0 : 1; border.color: win.line
        opacity: win.pressed && !waiting ? .5 : 1
        activeFocusOnTab: true
        Accessible.role: Accessible.Button; Accessible.name: label
        Keys.onReturnPressed: win.press(action); Keys.onEnterPressed: win.press(action); Keys.onSpacePressed: win.press(action)
        Rectangle { anchors.fill: parent; anchors.margins: -5; radius: height / 2; color: "transparent"; border.width: 2; border.color: win.text; visible: push.activeFocus }
        Text {
            id: words
            anchors.centerIn: parent
            text: push.waiting ? "One moment" : push.label
            color: push.strong ? win.ink : push.quiet ? (area.containsMouse ? win.text : win.muted) : win.text
            font.pixelSize: push.quiet ? 15 : 17; font.weight: push.quiet ? Font.Normal : Font.DemiBold
        }
        MouseArea { id: area; anchors.fill: parent; hoverEnabled: true; cursorShape: Qt.PointingHandCursor; onClicked: win.press(push.action) }
    }

    // The ribbon of the logo. It closes from the nose to the brow while something is being done, and it is lit while
    // the stream is on.
    component Ribbon: Canvas {
        id: ribbon
        property real done: 1
        property bool lit: true
        property var half: []
        onDoneChanged: requestPaint(); onLitChanged: requestPaint(); onWidthChanged: requestPaint(); onHeightChanged: requestPaint()
        Behavior on done { NumberAnimation { duration: 600; easing.type: Easing.OutCubic } }
        Component.onCompleted: {
            // the right half of docs/img/brand/mark.svg, nose to brow, as points at even distances
            const raw = [];
            const curve = (a, b, c, d) => { for (let i = 0; i <= 40; ++i) { const t = i / 40, u = 1 - t;
                raw.push([u*u*u*a[0] + 3*u*u*t*b[0] + 3*u*t*t*c[0] + t*t*t*d[0], u*u*u*a[1] + 3*u*u*t*b[1] + 3*u*t*t*c[1] + t*t*t*d[1]]); } };
            curve([256, 318], [292, 318], [300, 352], [326, 352]);
            raw.push([362, 352]);
            for (let i = 1; i <= 60; ++i) { const a = Math.PI / 2 - Math.PI * i / 60; raw.push([362 + 96 * Math.cos(a), 256 + 96 * Math.sin(a)]); }
            raw.push([256, 160]);
            half = raw;
            requestPaint();
        }
        onPaint: {
            const c = getContext("2d");
            c.reset();
            const k = Math.min(width / 460, height / 250);
            c.translate(width / 2, height / 2); c.scale(k, k); c.translate(-256, -256);
            c.lineWidth = 46; c.lineCap = "round"; c.lineJoin = "round";
            const stroke = (share, style) => {
                let all = 0;
                for (let i = 1; i < half.length; ++i) all += Math.hypot(half[i][0] - half[i-1][0], half[i][1] - half[i-1][1]);
                c.strokeStyle = style; c.beginPath();
                const right = [half[0]];
                let left = all * share;
                for (let i = 1; i < half.length && left > 0; ++i) {
                    const a = half[i-1], b = half[i], step = Math.hypot(b[0] - a[0], b[1] - a[1]), t = step ? Math.min(1, left / step) : 1;
                    right.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]); left -= step;
                }
                for (let i = right.length - 1; i >= 0; --i) i === right.length - 1 ? c.moveTo(right[i][0], right[i][1]) : c.lineTo(right[i][0], right[i][1]);
                for (const p of right) c.lineTo(512 - p[0], p[1]);
                if (share >= 1) c.closePath();
                c.stroke();
            };
            if (!half.length) return;
            stroke(1, "#1B2841");
            const g = c.createLinearGradient(120, 356, 392, 170);
            g.addColorStop(0, "#4B3BFF"); g.addColorStop(.42, "#39D0FF"); g.addColorStop(.78, "#8FA6FF"); g.addColorStop(1, "#B98BFF");
            if (lit && done > 0) stroke(Math.max(.002, done), g);
        }
    }

    // ------------------------------------------------------------------ left: the ribbon, or the code for the phone
    Rectangle {
        id: side
        width: Math.round(win.width * .42); height: win.height; color: win.deep
        readonly property bool code: !!win.view.code

        Ribbon {
            anchors.horizontalCenter: parent.horizontalCenter
            width: parent.code ? 128 : Math.min(parent.width * .74, 320); height: width * .55
            y: parent.code ? Math.max(28, (parent.height - paper.height) / 2 - height - 18) : (parent.height - height) / 2
            done: win.view.screen === "working" ? (win.view.done || 0) : win.view.screen === "error" ? (win.view.done || 0) : 1
            lit: win.view.on !== false
        }
        Rectangle {
            id: paper
            visible: side.code
            anchors.horizontalCenter: parent.horizontalCenter
            y: Math.max(116, (parent.height - height) / 2)
            width: Math.min(parent.width - 72, parent.height - 220, 270); height: width; radius: 14; color: "white"
            Image { anchors.fill: parent; anchors.margins: 4; source: win.view.code || ""; smooth: false; fillMode: Image.PreserveAspectFit }
        }
        Text {
            visible: side.code
            anchors.horizontalCenter: parent.horizontalCenter
            y: paper.y + paper.height + 18; width: parent.width - 60; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
            text: "Point the camera of a phone here"; color: win.muted; font.pixelSize: 15
        }
    }

    // ------------------------------------------------------------------ right: what it is about, and what to press
    Item {
        anchors { left: side.right; right: parent.right; top: parent.top; bottom: parent.bottom; leftMargin: 48; rightMargin: 44; topMargin: 44; bottomMargin: 36 }

        Flickable {                  // long words in a small window move, and never lie under the buttons
            id: room
            width: parent.width; height: parent.height - buttons.height - 24
            contentHeight: Math.max(height, words.height); interactive: contentHeight > height; clip: interactive
            boundsBehavior: Flickable.StopAtBounds
            Rectangle {              // says that there is more
                visible: room.interactive; z: 1; x: room.width - 4; width: 4; radius: 2; color: win.line
                height: Math.max(24, room.height * room.height / room.contentHeight); y: room.contentY + room.contentY * room.height / room.contentHeight
            }
            Column {
                id: words
                width: room.width - (room.contentHeight > room.height ? 16 : 0); spacing: 14
                y: Math.max(0, (room.height - height) / 2)
                Text { width: parent.width; wrapMode: Text.WordWrap; text: win.view.title || ""; color: win.text; font.pixelSize: 31; font.weight: Font.DemiBold; lineHeight: 1.08 }
                Text { width: parent.width; wrapMode: Text.WordWrap; visible: text !== ""; text: win.view.text || ""; color: win.muted; font.pixelSize: 17; lineHeight: 1.2; textFormat: Text.PlainText }
                Column {
                    visible: !!win.view.address
                    width: parent.width; spacing: 4; topPadding: 4
                    Text { width: parent.width; text: win.view.address || ""; color: win.sky; font.pixelSize: 27; font.weight: Font.DemiBold; fontSizeMode: Text.HorizontalFit; minimumPixelSize: 16 }
                    Text { width: parent.width; visible: text !== ""; wrapMode: Text.WrapAnywhere; text: win.view.name ? "or " + win.view.name : ""; color: win.muted; font.pixelSize: 15 }
                }
                Rectangle {
                    visible: !!win.view.notice
                    width: parent.width; height: notice.implicitHeight + 28; radius: 12; color: "transparent"; border.width: 1; border.color: win.view.screen === "error" ? "#6B3A3A" : win.line
                    Text { id: notice; x: 16; y: 14; width: parent.width - 32; wrapMode: Text.Wrap; textFormat: Text.PlainText; text: win.view.notice || ""; color: win.view.screen === "error" ? win.warm : win.text; font.pixelSize: 15; lineHeight: 1.18 }
                }
            }
        }

        Flow {
            id: buttons
            anchors.bottom: parent.bottom
            width: parent.width; spacing: 12
            // the first is what Enter presses, so it is never the one that closes a game or removes something
            Repeater {
                id: rows
                model: win.view.buttons ? win.view.buttons.length : 0
                Push {
                    required property int index
                    readonly property var it: win.view.buttons && win.view.buttons[index] || ["", ""]
                    label: it[0]; action: it[1]; strong: it[2] === "strong"; quiet: it[2] === "quiet"
                }
            }
        }
    }
}
