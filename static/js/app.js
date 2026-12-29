/* ==========================================================================
   COREX — Theme & High-End Motion Engine
   Light / Dark Toggle · Spotlight Glow · Scroll Reveals · KPI Count-Up
   ========================================================================== */

(function () {
    const STORAGE_KEY = "corex-theme";
    const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    /* ---------- Theme toggle ---------- */
    function getPreferredTheme() {
        try {
            const saved = localStorage.getItem(STORAGE_KEY);
            if (saved === "light" || saved === "dark") return saved;
        } catch (_) {}
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
            ? "dark"
            : "light";
    }

    function applyTheme(theme, animate) {
        const root = document.documentElement;
        if (animate && !reducedMotion) {
            root.classList.add("theme-transitioning");
            window.clearTimeout(root.__cxThemeTimer);
            root.__cxThemeTimer = window.setTimeout(() => {
                root.classList.remove("theme-transitioning");
            }, 420);
        }
        root.setAttribute("data-theme", theme);
        try { localStorage.setItem(STORAGE_KEY, theme); } catch (_) {}

        document.querySelectorAll("[data-theme-toggle]").forEach(btn => {
            const isDark = theme === "dark";
            btn.setAttribute("aria-pressed", String(isDark));
            btn.setAttribute("aria-label", isDark ? "Switch to light theme" : "Switch to dark theme");
            btn.setAttribute("title", isDark ? "Light theme" : "Dark theme");
        });
    }

    // Ensure initial attribute & button state sync on load
    applyTheme(document.documentElement.getAttribute("data-theme") || getPreferredTheme(), false);

    document.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-theme-toggle]");
        if (!btn) return;
        const current = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
        applyTheme(current === "dark" ? "light" : "dark", true);
    });

    const campusEntry = document.getElementById("campusEntry");
    const campusEnterLink = document.querySelector("[data-campus-enter]");
    if (campusEntry && campusEnterLink) {
        window.requestAnimationFrame(() => campusEntry.classList.add("is-ready"));
        campusEnterLink.addEventListener("click", (event) => {
            if (event.button !== undefined && event.button !== 0) return;
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || reducedMotion) return;
            event.preventDefault();
            if (campusEntry.classList.contains("is-entering")) return;
            campusEntry.classList.add("is-entering");
            window.setTimeout(() => window.location.assign(campusEnterLink.href), 950);
        });
    }

    /* ---------- Legacy welcome/sidebar hooks ---------- */
    const enterButton = document.getElementById("enterCampus");
    const welcomeScreen = document.getElementById("welcomeScreen");
    const dashboard = document.getElementById("campusDashboard");

    if (enterButton && welcomeScreen && dashboard) {
        enterButton.addEventListener("click", () => {
            welcomeScreen.style.display = "none";
            dashboard.classList.add("active");
            window.scrollTo({ top: 0, behavior: "smooth" });
        });
    }

    document.querySelectorAll(".sidebar-nav .nav-link").forEach(link => {
        link.addEventListener("click", function () {
            document.querySelectorAll(".sidebar-nav .nav-link").forEach(item => item.classList.remove("active"));
            this.classList.add("active");
        });
    });

    /* ---------- Responsive app sidebar ---------- */
    const appSidebar = document.getElementById("appSidebar");
    const appSidebarBackdrop = document.getElementById("appSidebarBackdrop");
    const sidebarTriggers = Array.from(document.querySelectorAll("[data-sidebar-open]"));
    const sidebarCloseButton = document.querySelector("[data-sidebar-close]");
    const mobileNavigation = window.matchMedia("(max-width: 900px)");
    const appMain = appSidebar?.closest(".app-shell")?.querySelector(".main-content");
    const mobileDock = document.querySelector(".mobile-dock");

    if (appSidebar && appSidebarBackdrop && sidebarTriggers.length) {
        let activeSidebarTrigger = null;

        const setSidebarOpen = (isOpen, restoreFocus) => {
            if (!mobileNavigation.matches) return;
            appSidebar.classList.toggle("is-open", isOpen);
            appSidebarBackdrop.hidden = !isOpen;
            appSidebar.setAttribute("aria-hidden", String(!isOpen));
            appSidebar.inert = !isOpen;
            if (appMain) appMain.inert = isOpen;
            if (mobileDock) mobileDock.inert = isOpen;
            sidebarTriggers.forEach(trigger => {
                trigger.setAttribute("aria-expanded", String(isOpen));
            });
            document.documentElement.classList.toggle("app-sidebar-open", isOpen);
            document.body.classList.toggle("app-sidebar-open", isOpen);
            if (isOpen) {
                sidebarCloseButton?.focus();
            } else if (restoreFocus && activeSidebarTrigger?.isConnected) {
                activeSidebarTrigger.focus();
            }
        };

        const syncSidebarToViewport = () => {
            const isMobile = mobileNavigation.matches;
            appSidebar.classList.remove("is-open");
            appSidebarBackdrop.hidden = true;
            appSidebar.setAttribute("aria-hidden", String(isMobile));
            appSidebar.inert = isMobile;
            if (appMain) appMain.inert = false;
            if (mobileDock) mobileDock.inert = false;
            sidebarTriggers.forEach(trigger => trigger.setAttribute("aria-expanded", "false"));
            document.documentElement.classList.remove("app-sidebar-open");
            document.body.classList.remove("app-sidebar-open");
        };

        sidebarTriggers.forEach(trigger => {
            trigger.addEventListener("click", () => {
                activeSidebarTrigger = trigger;
                setSidebarOpen(!appSidebar.classList.contains("is-open"), true);
            });
        });
        sidebarCloseButton?.addEventListener("click", () => setSidebarOpen(false, true));
        appSidebarBackdrop.addEventListener("click", () => setSidebarOpen(false, true));
        appSidebar.querySelectorAll(".sidebar-nav a").forEach(link => {
            link.addEventListener("click", () => setSidebarOpen(false, false));
        });
        document.addEventListener("keydown", event => {
            if (event.key === "Escape" && appSidebar.classList.contains("is-open")) {
                setSidebarOpen(false, true);
            }
        });
        if (mobileNavigation.addEventListener) {
            mobileNavigation.addEventListener("change", syncSidebarToViewport);
        } else {
            mobileNavigation.addListener(syncSidebarToViewport);
        }
        syncSidebarToViewport();
    }

    const topbarPageTitle = document.querySelector(".topbar-page-title");
    const pageHeading = document.querySelector(".page-heading h1");
    if (topbarPageTitle && pageHeading) {
        topbarPageTitle.textContent = pageHeading.textContent.trim();
    }

    /* ---------- Cute sign-in loading animation ---------- */
    const loginForm = document.getElementById("loginForm");
    const passwordInput = document.getElementById("password");
    const passwordToggle = document.querySelector("[data-password-toggle]");
    if (loginForm && passwordInput && passwordToggle) {
        passwordToggle.addEventListener("click", () => {
            const showPassword = passwordInput.type === "password";
            passwordInput.type = showPassword ? "text" : "password";
            passwordToggle.setAttribute("aria-pressed", String(showPassword));
            passwordToggle.setAttribute("aria-label", showPassword ? "Hide password" : "Show password");
            passwordToggle.closest(".password-control").classList.toggle("is-visible", showPassword);
        });
    }

    const cuteLoader = document.getElementById("cuteLoader");
    if (loginForm && cuteLoader) {
        loginForm.addEventListener("submit", () => {
            cuteLoader.classList.add("active");
            cuteLoader.setAttribute("aria-hidden", "false");
            const btn = loginForm.querySelector(".login-submit");
            if (btn) btn.disabled = true;
        });
        window.addEventListener("pageshow", () => {
            cuteLoader.classList.remove("active");
            cuteLoader.setAttribute("aria-hidden", "true");
            const btn = loginForm.querySelector(".login-submit");
            if (btn) btn.disabled = false;
        });
    }

    if (reducedMotion) return;

    /* ---------- Top scroll progress bar & hero scroll parallax ---------- */
    const progressEl = document.getElementById("scrollProgress");
    const heroImgParallax = document.querySelector(".hero-frame-clean img");
    if (progressEl || heroImgParallax) {
        let scrollRaf = null;
        const updateScroll = () => {
            const y = window.scrollY || 0;
            if (progressEl) {
                const doc = document.documentElement;
                const max = doc.scrollHeight - doc.clientHeight;
                const ratio = max > 0 ? Math.min(Math.max(y / max, 0), 1) : 0;
                progressEl.style.transform = `scaleX(${ratio.toFixed(4)})`;
            }
            if (heroImgParallax && y < 700) {
                heroImgParallax.style.objectPosition = `50% ${(50 + y * 0.035).toFixed(2)}%`;
            }
            scrollRaf = null;
        };
        window.addEventListener("scroll", () => {
            if (!scrollRaf) scrollRaf = window.requestAnimationFrame(updateScroll);
        }, { passive: true });
        updateScroll();
    }

    /* ---------- Cursor-reactive spotlight glow ---------- */
    const SPOT_SELECTOR = ".stat-card, .management-card, .operation-item, .bento-hero, .svc-card, .cx-card, .cx-kpi, .hb-card";
    let activeCard = null;
    let rafId = null;
    let nextX = 0;
    let nextY = 0;

    document.addEventListener("pointermove", (e) => {
        const card = e.target.closest(SPOT_SELECTOR);
        if (!card) return;
        const rect = card.getBoundingClientRect();
        nextX = e.clientX - rect.left;
        nextY = e.clientY - rect.top;
        activeCard = card;
        if (rafId) return;
        rafId = window.requestAnimationFrame(() => {
            if (activeCard) {
                activeCard.style.setProperty("--mx", nextX + "px");
                activeCard.style.setProperty("--my", nextY + "px");
            }
            rafId = null;
        });
    }, { passive: true });

    /* ---------- Scroll-triggered staggered reveals ---------- */
    const revealTargets = Array.from(document.querySelectorAll(
        "[data-reveal], .stats-grid > .stat-card, .two-col > .management-card, .operations-grid > .operation-item, .calendar-list > .event-row, .hero-stats-row > .hero-stat"
    ));

    if ("IntersectionObserver" in window && revealTargets.length) {
        revealTargets.forEach((el, idx) => {
            el.classList.add("reveal-ready");
            // Stagger siblings cleanly within small groups
            const parent = el.parentElement;
            const siblingIndex = parent ? Array.from(parent.children).indexOf(el) : idx;
            const delay = Math.min(siblingIndex, 8) * 55;
            el.style.setProperty("--reveal-delay", delay + "ms");
        });

        const io = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
                if (entry.isIntersecting) {
                    entry.target.classList.add("is-visible");
                    io.unobserve(entry.target);
                }
            });
        }, { threshold: 0.08, rootMargin: "0px 0px -24px 0px" });

        revealTargets.forEach(el => io.observe(el));

        // Safety net: ensure above-the-fold items never stay hidden
        window.setTimeout(() => {
            revealTargets.forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.top < window.innerHeight + 60) el.classList.add("is-visible");
            });
        }, 380);
    }

    /* ---------- Smooth KPI count-up ---------- */
    document.querySelectorAll(".stat-card h2, .cx-kpi-value, .hero-stat strong[data-count]").forEach(el => {
        const raw = (el.textContent || "").trim();
        if (!/^\d{1,6}$/.test(raw)) return;
        const target = parseInt(raw, 10);
        if (!target || target > 99999) return;
        const duration = 720;
        const start = performance.now();
        el.textContent = "0";
        function tick(now) {
            const t = Math.min((now - start) / duration, 1);
            const eased = 1 - Math.pow(1 - t, 3);
            el.textContent = String(Math.round(eased * target));
            if (t < 1) window.requestAnimationFrame(tick);
            else el.textContent = raw;
        }
        window.requestAnimationFrame(tick);
    });

    /* ---------- Subtle 3D tilt parallax on hero media frame ---------- */
    const heroFrame = document.querySelector(".hero-frame");
    if (heroFrame && window.matchMedia("(pointer: fine)").matches) {
        let tiltRaf = null;
        heroFrame.addEventListener("pointermove", (e) => {
            const r = heroFrame.getBoundingClientRect();
            const px = (e.clientX - r.left) / r.width - 0.5;
            const py = (e.clientY - r.top) / r.height - 0.5;
            if (tiltRaf) return;
            tiltRaf = window.requestAnimationFrame(() => {
                heroFrame.style.transform = `perspective(1100px) rotateY(${(px * 4.5).toFixed(2)}deg) rotateX(${(-py * 4.5).toFixed(2)}deg)`;
                tiltRaf = null;
            });
        });
        heroFrame.addEventListener("pointerleave", () => {
            heroFrame.style.transform = "";
        });
    }

    /* ---------- Magnetic primary CTA nudge ---------- */
    if (window.matchMedia("(pointer: fine)").matches) {
        document.querySelectorAll(".enter-button, .bento-hero-btn:not(.ghost), .closing-btn").forEach(btn => {
            btn.addEventListener("pointermove", (e) => {
                const r = btn.getBoundingClientRect();
                const dx = (e.clientX - r.left - r.width / 2) * 0.14;
                const dy = (e.clientY - r.top - r.height / 2) * 0.18;
                btn.style.transform = `translate3d(${dx.toFixed(1)}px, ${dy.toFixed(1)}px, 0)`;
            });
            btn.addEventListener("pointerleave", () => {
                btn.style.transform = "";
            });
        });
    }
})();
