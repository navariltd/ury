(function () {
	if (!("serviceWorker" in navigator)) return;

	if (!document.querySelector('link[rel="manifest"]')) {
		const manifest = document.createElement("link");
		manifest.rel = "manifest";
		manifest.href = "/assets/ury/manifest.json";
		document.head.appendChild(manifest);
	}

	if (!document.querySelector('meta[name="theme-color"]')) {
		const theme = document.createElement("meta");
		theme.name = "theme-color";
		theme.content = "#1236d4";
		document.head.appendChild(theme);
	}
	if (!document.querySelector('link[rel="apple-touch-icon"]')) {
		const icon = document.createElement("link");
		icon.rel = "apple-touch-icon";
		icon.href = "/assets/ury/ury-pwa-192.png";
		document.head.appendChild(icon);
	}
	if (!document.querySelector('meta[name="apple-mobile-web-app-capable"]')) {
		const capable = document.createElement("meta");
		capable.name = "apple-mobile-web-app-capable";
		capable.content = "yes";
		document.head.appendChild(capable);
	}

	if (window.location.pathname === "/desk" || window.location.pathname.startsWith("/desk/")) {
		window.addEventListener("load", function () {
			navigator.serviceWorker.register("/desk/sw.js", { scope: "/desk/" }).catch(function (error) {
				console.error("[URY] PWA service worker registration failed", error);
			});
		});
	}
})();
