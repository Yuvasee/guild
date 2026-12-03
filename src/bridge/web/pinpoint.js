// Bridge adds this to the dashboard, /p pages and review docs when the pinpoint bundle is installed. Shift+` or the
// button opens it; the report goes to bridge, which saves it and hands it to the page's owner.
(() => {
  const me = document.currentScript;
  if (window.bridgePinpoint) return;
  const key = me?.dataset.key;
  // A review doc's snapshot reads each image again from the doc's opaque origin, which the server allows only with the
  // doc's key; the server's own images get it, other sites' never. A key from before a server restart is replaced.
  const keyImages = () => {
    for (const img of key ? Array.from(document.images) : []) {
      let url;
      try {
        url = new URL(img.src);
      } catch {
        continue;
      }
      const keyed = url.searchParams.has("k");
      if (url.origin !== location.origin || (url.search && !keyed) || url.search === `?k=${key}`) continue;
      url.search = `?k=${key}`;
      img.src = url.href;
    }
  };
  keyImages();
  window.bridgePinpoint = "loading";
  const printStyle = document.createElement("style");
  // The library styles its host inline.
  printStyle.textContent = "@media print{pinpoint-widget{display:none!important}}";
  printStyle.setAttribute("data-bridge-added", "pinpoint");
  (document.head || document.documentElement).appendChild(printStyle);
  const lib = document.createElement("script");
  lib.src = "/pinpoint/lib.js";
  lib.onload = () => {
    window.bridgePinpoint = window.Pinpoint.createPinpoint({
      // The page snapshot never asks to share the tab.
      capture: "dom",
      button: true,
      // A review doc posts to its own address with its own key; the other pages need neither.
      transport: window.Pinpoint.httpTransport({ url: me?.dataset.url || "/api/pinpoint", key }),
      host: {
        // The dashboard holds its refresh while this is set: the library reads the page under a circle at send time.
        onOpen: () => {
          window.bridgePinpointOpen = true;
          keyImages();
        },
        onClose: () => {
          window.bridgePinpointOpen = false;
        },
      },
    });
  };
  (document.head || document.documentElement).appendChild(lib);
})();
