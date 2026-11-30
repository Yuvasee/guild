// Bridge adds this to the dashboard and /p pages when the pinpoint bundle is installed. Shift+` or the button opens
// it; the report goes to bridge, which saves it and hands it to the page's owner.
(() => {
  if (window.bridgePinpoint) return;
  window.bridgePinpoint = "loading";
  const lib = document.createElement("script");
  lib.src = "/pinpoint/lib.js";
  lib.onload = () => {
    window.bridgePinpoint = window.Pinpoint.createPinpoint({
      // The page snapshot never asks to share the tab.
      capture: "dom",
      button: true,
      transport: window.Pinpoint.httpTransport({ url: "/api/pinpoint" }),
      host: {
        // The dashboard holds its refresh while this is set: the library reads the page under a circle at send time.
        onOpen: () => {
          window.bridgePinpointOpen = true;
        },
        onClose: () => {
          window.bridgePinpointOpen = false;
        },
      },
    });
  };
  (document.head || document.documentElement).appendChild(lib);
})();
