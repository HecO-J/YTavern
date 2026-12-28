import { render } from "preact";
import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/chat.css";
import "./styles/composer.css";
import "./styles/settings.css";
import "./styles/memoryLibrary.css";
import "./components/context/ContextCanvas.css";
import "./components/context/ContextWorkbench.css";
import "./styles/modelSetup.css";
import "./styles/widgets.css";
import "./styles/themes.css";
import "./styles/galgame.css";
import { RecoveryBoundary } from "./components/settings/SettingsShared";
import { App } from "./App";
import { CharacterOutput } from "./components/CharacterOutput";

import { getDesktopApi, isDesktopApp, subscribeDesktopState } from "./utils/desktopBridge";

import { installClientLogReporter } from "./utils/clientLogReporter";

installClientLogReporter();

function syncDesktopWindow() {
  subscribeDesktopState(state => {
    if (!getDesktopApi()) return;
    const root = document.documentElement;
    if (root.dataset.desktopMode !== state.mode) root.dataset.desktopMode = state.mode;
    root.dataset.alwaysOnTop = String(state.always_on_top);
  });
}
if (isDesktopApp()) syncDesktopWindow();
else window.addEventListener("pywebviewready", syncDesktopWindow, {once: true});

const characterOnly = new URLSearchParams(location.search).get("stage") === "character";
if (characterOnly) document.documentElement.classList.add("character-only");
render(<RecoveryBoundary>{characterOnly ? <CharacterOutput /> : <App />}</RecoveryBoundary>, document.getElementById("app")!);
