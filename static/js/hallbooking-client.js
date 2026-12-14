/**
 * Hall Booking API client - framework independent (plain JS, no dependencies).
 * Works in the browser (<script>), React / Vue / Angular (import), and Node 18+.
 *
 *   const api = new HallBookingClient("http://localhost:5000");   // or "" if served from same origin
 *   await api.login("me@college.edu", "password");
 *   const blocks = await api.getBlocks();
 *   const day = await api.getAvailability(1, "2026-12-20");
 *   await api.createBooking({ hall_id: 1, title: "Tech Talk", date: "2026-12-20",
 *                             start_time: "10:00", end_time: "12:00", attendees: 200 });
 *
 * Every method returns the `data` part of the response and throws HallBookingError on failure
 * (error.status, error.code, error.message, error.details). `api.lastMeta` holds pagination info.
 */
(function (root) {
  class HallBookingError extends Error {
    constructor(message, status, code, details) {
      super(message);
      this.name = "HallBookingError";
      this.status = status;
      this.code = code;
      this.details = details;
    }
  }

  class HallBookingClient {
    constructor(baseUrl = "", options = {}) {
      this.baseUrl = baseUrl.replace(/\/$/, "");
      this.onUnauthorized = options.onUnauthorized || null; // called on 401 (e.g. redirect to login)
      this.lastMeta = null;
      this.token = options.bearerToken || null;
      this.sessionActive = false;
    }

    // ---------- token handling
    _csrfToken() {
      if (typeof document === "undefined") return "";
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (meta && meta.content) return meta.content;
      const item = document.cookie.split("; ").find(v => v.startsWith("hall_csrf="));
      return item ? decodeURIComponent(item.slice("hall_csrf=".length)) : "";
    }
    setToken(token) {
      this.token = token || null;
    }
    get isLoggedIn() { return this.sessionActive; }

    // ---------- core request
    async request(method, path, { params, body } = {}) {
      let url = this.baseUrl + "/api" + path;
      if (params) {
        const q = new URLSearchParams();
        Object.entries(params).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") q.append(k, v); });
        const s = q.toString();
        if (s) url += "?" + s;
      }
      const headers = {};
      if (body !== undefined) headers["Content-Type"] = "application/json";
      if (this.token) headers["Authorization"] = "Bearer " + this.token;
      const csrf = this._csrfToken();
      if (csrf) headers["X-CSRF-Token"] = csrf;
      const options = { method, headers, credentials: "include",
        body: body !== undefined ? JSON.stringify(body) : undefined };

      let res;
      try {
        res = await fetch(url, options);
      } catch (e) {
        throw new HallBookingError("Cannot reach the server. Check your connection.", 0, "network_error");
      }
      if (res.status === 401 && path !== "/auth/refresh" && path !== "/auth/login"
          && (this.sessionActive || this._csrfToken())) {
        try {
          const refreshed = await fetch(this.baseUrl + "/api/auth/refresh", {
            method: "POST", credentials: "include",
            headers: this._csrfToken() ? { "X-CSRF-Token": this._csrfToken() } : {}
          });
          if (refreshed.ok) {
            const refreshedCsrf = this._csrfToken();
            if (refreshedCsrf) options.headers["X-CSRF-Token"] = refreshedCsrf;
            res = await fetch(url, options);
          }
          else this.sessionActive = false;
        } catch (e) {
          this.sessionActive = false;
        }
      }
      let json = null;
      try { json = await res.json(); } catch (e) { /* non-JSON */ }
      if (!res.ok || !json || json.success === false) {
        const err = (json && json.error) || {};
        if (res.status === 401 && err.code !== "invalid_credentials") {
          this.sessionActive = false;
          if (this.onUnauthorized) this.onUnauthorized();
        }
        throw new HallBookingError(err.message || "Request failed (" + res.status + ")", res.status, err.code || "error", err.details);
      }
      this.lastMeta = json.meta || null;
      return json.data;
    }

    // ---------- auth
    async register(payload) { const d = await this.request("POST", "/auth/register", { body: payload }); this.sessionActive = true; return d.user; }
    async login(email, password, remember_me = true) {
      const d = await this.request("POST", "/auth/login", { body: { email, password, remember_me } });
      this.sessionActive = true;
      return d.user;
    }
    async logout() {
      try { await this.request("POST", "/auth/logout"); }
      finally { this.setToken(null); this.sessionActive = false; }
    }
    async me() {
      const user = await this.request("GET", "/auth/me");
      this.sessionActive = true;
      return user;
    }
    changePassword(current_password, new_password) { return this.request("POST", "/auth/change-password", { body: { current_password, new_password } }); }
    requestPasswordReset(email) { return this.request("POST", "/auth/forgot-password", { body: { email } }); }
    resetPassword(token, new_password) {
      return this.request("POST", "/auth/reset-password", { body: { token, new_password } });
    }

    // ---------- venues
    getBlocks(params) { return this.request("GET", "/blocks", { params }); }
    getHalls(params) { return this.request("GET", "/halls", { params }); }          // block_id, type, min_capacity, q
    getHall(id) { return this.request("GET", "/halls/" + id); }
    getSeatLayout(hallId, date, session) {
      return this.request("GET", `/halls/${hallId}/seat-layout`, { params: { date, session } });
    }
    createSeatReservation(payload) {
      return this.request("POST", "/seat-reservations", { body: payload });
    }
    getSeatReservations() { return this.request("GET", "/seat-reservations"); }
    cancelSeatReservation(id) {
      return this.request("POST", `/seat-reservations/${id}/cancel`);
    }

    // ---------- availability
    getAvailability(hallId, date) { return this.request("GET", `/halls/${hallId}/availability`, { params: { date } }); }
    checkAvailability({ hall_id, date, start_time, end_time }) { return this.request("POST", "/availability/check", { body: { hall_id, date, start_time, end_time } }); }
    searchAvailableHalls(params) { return this.request("GET", "/availability/search", { params }); } // date,start_time,end_time,min_capacity,block_id,type
    getCalendar(params) { return this.request("GET", "/bookings/calendar", { params }); }            // date_from,date_to,hall_id,block_id,include_pending

    // ---------- bookings
    createBooking(payload) { return this.request("POST", "/bookings", { body: payload }); }
    updateBooking(id, payload) { return this.request("PUT", "/bookings/" + id, { body: payload }); }
    getBookings(params) { return this.request("GET", "/bookings", { params }); }     // status,hall_id,block_id,date,date_from,date_to,q,page,per_page
    getHodPendingBookings(params) { return this.request("GET", "/bookings/hod/pending", { params }); }
    getCampusAdminPendingBookings(params) { return this.request("GET", "/bookings/admin/pending", { params }); }
    getBooking(id) { return this.request("GET", "/bookings/" + id); }
    cancelBooking(id, reason) { return this.request("POST", `/bookings/${id}/cancel`, { body: { reason } }); }

    // ---------- admin
    approveBooking(id, remark) { return this.request("POST", `/bookings/${id}/approve`, { body: { remark } }); }
    rejectBooking(id, remark) { return this.request("POST", `/bookings/${id}/reject`, { body: { remark } }); }
    hodReview(id, action, remark) { return this.request("POST", `/bookings/${id}/hod-review`, { body: { action, remark } }); }
    getStats() { return this.request("GET", "/bookings/stats/summary"); }
    getUsers(params) { return this.request("GET", "/users", { params }); }
    updateUser(id, payload) { return this.request("PUT", "/users/" + id, { body: payload }); }
    createBlock(payload) { return this.request("POST", "/blocks", { body: payload }); }
    updateBlock(id, payload) { return this.request("PUT", "/blocks/" + id, { body: payload }); }
    createHall(payload) { return this.request("POST", "/halls", { body: payload }); }
    updateHall(id, payload) { return this.request("PUT", "/halls/" + id, { body: payload }); }

    // ---------- notifications
    getNotifications(params) { return this.request("GET", "/notifications", { params }); } // unread=1 ; lastMeta.unread_count
    getUnreadCount() { return this.request("GET", "/notifications/unread-count"); }
    markNotificationRead(id) { return this.request("POST", `/notifications/${id}/read`); }
    markAllNotificationsRead() { return this.request("POST", "/notifications/read-all"); }
    getNotificationPreferences() { return this.request("GET", "/notifications/preferences"); }
    updateNotificationPreferences(preferences) {
      return this.request("PUT", "/notifications/preferences", { body: preferences });
    }
  }

  if (typeof module !== "undefined" && module.exports) module.exports = { HallBookingClient, HallBookingError };
  root.HallBookingClient = HallBookingClient;
  root.HallBookingError = HallBookingError;
})(typeof window !== "undefined" ? window : globalThis);
