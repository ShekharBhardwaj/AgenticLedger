import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import Join from "./views/Join";
import "./styles.css";
import "./facelift.css";
import "./workspace.css";
import "./views/gateway.css";

// An invite carries its secret after the #, which a browser sends to no server.
const invite = /^#join=([\w-]+)$/.exec(window.location.hash)?.[1];

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {invite ? <Join link={invite} /> : <App />}
  </React.StrictMode>,
);
