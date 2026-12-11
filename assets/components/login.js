import { LitElement, html, nothing } from "lit";

// Shown when Govee wants the verification code that it emailed. The code is
// sent in the body of a request, never in a URL.

const PROMPTS = {
  code_sent:
    "Govee emailed a verification code to your account's address. " +
    "Enter it here within about 15 minutes.",
  code_not_sent:
    "Govee needs a verification code, but no email could be requested. " +
    "Use Send again.",
  code_rejected:
    "Govee rejected that code. Enter the newest one, or use Send again.",
};

// How often to ask the bridge where the sign-in stands: while it is in
// progress in any way, and otherwise
const POLL_BUSY_MS = 3000;
const POLL_IDLE_MS = 30000;
const IDLE_STATES = new Set(["not_configured", "signed_in", "retrying"]);

// Polls that fail in a row before the page says so
const UNREACHABLE_AFTER = 3;

export class Login extends LitElement {
  static properties = {
    _status: { state: true },
    _message: { state: true },
    _sending: { state: true },
    _resendIn: { state: true },
    _submitIn: { state: true },
    _awaiting: { state: true },
    _outcome: { state: true },
    _failures: { state: true },
  };

  _timer;
  _countdown;
  _outcomeTimer;
  // Counts polls, so that a reply which a later poll has overtaken is dropped
  _seq = 0;
  // Whether the last poll found nothing in progress
  _idle = false;

  constructor() {
    super();
    this._status = undefined;
    this._message = "";
    this._sending = false;
    this._resendIn = 0;
    // Seconds until the bridge takes another code: it spaces them out, as
    // each one is a login at Govee
    this._submitIn = 0;
    // Whether this page sent a code whose outcome it has not seen yet
    this._awaiting = false;
    // What became of that code: "signed_in" or "retrying"
    this._outcome = "";
    this._failures = 0;
  }

  // As in the device list, so that the page's styles apply
  createRenderRoot() {
    return this;
  }

  connectedCallback() {
    super.connectedCallback();
    this._poll();
    this._countdown = setInterval(() => {
      if (this._resendIn > 0) {
        this._resendIn -= 1;
      }
      if (this._submitIn > 0) {
        this._submitIn -= 1;
      }
    }, 1000);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    clearTimeout(this._timer);
    clearTimeout(this._outcomeTimer);
    clearInterval(this._countdown);
  }

  async _poll() {
    clearTimeout(this._timer);
    const seq = ++this._seq;
    let status;
    try {
      const response = await fetch("../api/login");
      if (response.ok) {
        status = await response.json();
      }
    } catch (_) {
      // The bridge may be restarting; counted below
    }
    if (seq !== this._seq) {
      // A later poll is on its way, and its answer is the newer one
      return;
    }
    if (status) {
      this._failures = 0;
      this._apply(status);
    } else {
      this._failures += 1;
    }
    if (this.isConnected) {
      const idle =
        status && IDLE_STATES.has(status.state) && !this._awaiting;
      // After a failure the pace stays as it was
      const wait =
        idle || (!status && this._idle) ? POLL_IDLE_MS : POLL_BUSY_MS;
      this._idle = wait === POLL_IDLE_MS;
      this._timer = setTimeout(() => this._poll(), wait);
    }
  }

  _apply(status) {
    const before = this._status;
    if (before?.state !== status.state || before?.prompt !== status.prompt) {
      // What was said about the previous step no longer applies
      this._message = "";
    }
    if (this._awaiting && status.state !== "signing_in") {
      this._awaiting = false;
      if (status.state === "signed_in" || status.state === "retrying") {
        this._showOutcome(status.state);
      }
    }
    if (status.state === "code_required" || status.state === "signed_in") {
      // The notice about an unfinished check has been overtaken
      if (this._outcome === "retrying") {
        this._outcome = "";
      }
    }
    this._status = status;
    this._resendIn = status.resend_in;
    this._submitIn = status.submit_in ?? 0;
  }

  _showOutcome(outcome) {
    this._outcome = outcome;
    clearTimeout(this._outcomeTimer);
    if (outcome === "signed_in") {
      this._outcomeTimer = setTimeout(() => {
        this._outcome = "";
      }, 8000);
    }
  }

  async _post(path, body) {
    this._sending = true;
    this._message = "";
    let ok = false;
    try {
      const response = await fetch(`../api/login/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      ok = response.ok;
      if (!ok) {
        const reply = await response.json().catch(() => ({}));
        this._message = reply.msg ?? `The bridge answered ${response.status}.`;
      }
    } catch (_) {
      this._message = "The bridge could not be reached.";
    }
    return ok;
  }

  async _submit(event) {
    event.preventDefault();
    const input = this.querySelector("#gv-login-code");
    const code = input.value.trim();
    if (!code || this._submitIn > 0) {
      return;
    }
    const ok = await this._post("code", { code });
    this._awaiting = ok;
    // Asked only now, so that the answer is from after the code was taken
    await this._poll();
    this._sending = false;
    if (ok) {
      input.value = "";
    } else {
      await this.updateComplete;
      this.querySelector("#gv-login-code")?.focus();
    }
  }

  async _resend() {
    const ok = await this._post("resend", {});
    await this._poll();
    this._sending = false;
    if (ok) {
      this._message = "Asked Govee for another email.";
    }
  }

  render() {
    if (this._outcome === "signed_in") {
      return html`<div class="alert alert-success" role="status">
        Signed in to Govee.
      </div>`;
    }
    if (this._outcome === "retrying") {
      return html`<div class="alert alert-warning" role="status">
        The sign-in to Govee could not be completed. If the bridge is still
        running it tries again within a few minutes, and asks here again if it
        still needs a code. Its log says what went wrong.
      </div>`;
    }
    const state = this._status?.state;
    const checking = this._awaiting && state === "signing_in";
    if (state !== "code_required" && !checking) {
      return nothing;
    }
    const unreachable = this._failures >= UNREACHABLE_AFTER;
    const busy = checking || this._sending;
    return html`
      <form class="alert alert-warning gv-login" @submit=${this._submit}>
        <h2 class="h5">Govee verification code</h2>
        <p role="status">
          ${unreachable
            ? "The bridge cannot be reached. It may be restarting."
            : checking
              ? "Checking the code with Govee..."
              : (PROMPTS[this._status.prompt] ?? PROMPTS.code_sent)}
        </p>
        <div class="gv-login-row">
          <label for="gv-login-code" class="visually-hidden">
            Verification code
          </label>
          <input
            id="gv-login-code"
            class="form-control"
            name="code"
            inputmode="numeric"
            autocomplete="one-time-code"
            maxlength="32"
            placeholder="Code from the email"
            ?readonly=${busy}
            required
          />
          <button
            type="submit"
            class="btn btn-primary"
            ?disabled=${busy || this._submitIn > 0}
          >
            ${this._submitIn > 0 && !busy
              ? `Submit in ${this._submitIn} s`
              : "Submit"}
          </button>
          <button
            type="button"
            class="btn btn-outline-secondary"
            ?disabled=${busy || this._resendIn > 0}
            @click=${this._resend}
          >
            ${this._resendIn > 0
              ? `Send again in ${this._resendIn} s`
              : "Send again"}
          </button>
        </div>
        ${this._message
          ? html`<p class="mb-0 mt-2" role="status">${this._message}</p>`
          : nothing}
        <p class="small mb-0 mt-2">
          Devices are added to Home Assistant once the sign-in is complete.
        </p>
      </form>
    `;
  }
}

customElements.define("gv-login", Login);
