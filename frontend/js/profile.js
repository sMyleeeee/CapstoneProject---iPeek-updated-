/**
 * profile.js
 * ----------
 * Profile Settings page — accessible by any logged-in user.
 *
 * SECURITY: apiMe() confirms a valid session exists and now also
 * returns real stored profile data (email, contact) — not derived or
 * hardcoded values. If not logged in, redirects to index.html.
 */

let currentUser = null; /* full profile object from apiMe(), refreshed after saves */

/* ── Page guard ──────────────────────────────────────────────────────────── */

async function initNav() {
  let current = null;
  const applyIdentity = me => {
    applyNav(me.role);
    const avatar = document.getElementById("avatarEl");
    const rolePill = document.getElementById("rolePill");
    if (avatar) avatar.textContent = (me.full_name || me.username || "User").substring(0, 2).toUpperCase();
    if (rolePill) rolePill.textContent = me.role.charAt(0).toUpperCase() + me.role.slice(1);
  };
  try {
    current = await apiSessionUser(applyIdentity);
  } catch {
    apiLoginRedirect();
    return;
  }
  currentUser = current;
  populateProfile(currentUser);
  await loadProfileColleges();
  saveOriginalValues();
  document.body.style.visibility = "visible";
}
initNav();

/* ── Profile population ──────────────────────────────────────────────────── */

/**
 * Fills the profile card and form fields using real session data.
 * All values set via textContent or .value — never innerHTML with user data.
 *
 * @param {Object} me - { user_id, role, username, full_name, email, contact, department }
 */
function populateProfile(me) {
  const fullName = me.full_name || me.username || "User";
  const parts    = fullName.split(" ");
  const initials = fullName.substring(0, 2).toUpperCase();

  /* Profile card */
  document.getElementById("avatarInitials").textContent  = initials;
  document.getElementById("profileName").textContent     = fullName;
  document.getElementById("profileEmail").textContent    = me.email || "";
  document.getElementById("profileRolePill").textContent =
    me.role.charAt(0).toUpperCase() + me.role.slice(1);
  document.getElementById("metaId").textContent = me.username;

  /* Form fields — now populated from real stored data, not hardcoded */
  document.getElementById("firstName").value = parts[0] || "";
  document.getElementById("lastName").value  = parts.slice(1).join(" ") || "";
  document.getElementById("email").value     = me.email || "";
  document.getElementById("contact").value   = me.contact || "";
  document.getElementById("department").value = me.department || "";
}

/* Store original values so Cancel can restore them */
const origValues = {};

function saveOriginalValues() {
  ["firstName", "lastName", "email", "contact", "department"].forEach(id => {
    const el = document.getElementById(id);
    if (el) origValues[id] = el.value;
  });
}

/* ── Password strength meter ─────────────────────────────────────────────── */

/**
 * Updates the strength bar and label as the user types their new password.
 * @param {string} pw
 */
function checkStrength(pw) {
  const seg1 = document.getElementById("pwSeg1");
  const seg2 = document.getElementById("pwSeg2");
  const seg3 = document.getElementById("pwSeg3");
  const label = document.getElementById("pwLabel");
  const segs = [seg1, seg2, seg3];

  if (!pw) {
    segs.forEach(s => { s.className = "pw-segment"; });
    label.textContent = "";
    return;
  }

  let score = 0;
  if (pw.length >= 8)           score++;
  if (pw.length >= 12)          score++;
  if (/[A-Z]/.test(pw))         score++;
  if (/[0-9]/.test(pw))         score++;
  if (/[^A-Za-z0-9]/.test(pw)) score++;

  const levels = [
    { filled: 1, cls: "filled-weak",    text: "Weak"   },
    { filled: 1, cls: "filled-weak",    text: "Weak"   },
    { filled: 2, cls: "filled-medium",  text: "Medium" },
    { filled: 2, cls: "filled-medium",  text: "Medium" },
    { filled: 3, cls: "filled-strong",  text: "Strong" },
  ];

  const lvl = levels[Math.min(score, 4)];
  segs.forEach((s, i) => {
    s.className = "pw-segment";
    if (i < lvl.filled) s.classList.add(lvl.cls);
  });
  label.textContent = `Password strength: ${lvl.text}`;
}

/* ── Save changes ────────────────────────────────────────────────────────── */

/**
 * Persists profile edits (name/contact/department). Password changes use
 * the separate email-OTP flow below and are never sent from this form.
 */
async function saveChanges() {
  const firstName = document.getElementById("firstName").value.trim();
  const lastName  = document.getElementById("lastName").value.trim();
  const email     = document.getElementById("email").value.trim();
  const contact   = document.getElementById("contact").value.trim();

  if (!firstName || !lastName) { toast("First and last name are required.", "error"); return; }

  const fullName = `${firstName} ${lastName}`.trim();

  try {
    const updated = await apiUpdateProfile(fullName, email, contact, document.getElementById("department").disabled ? undefined : document.getElementById("department").value);
    currentUser = updated;
    populateProfile(updated);
    saveOriginalValues();
  } catch (e) {
    toast(`Failed to save profile: ${e.message}`, "error");
    return;
  }

  toast("Profile updated successfully.", "success");
}

/* ── Cancel ──────────────────────────────────────────────────────────────── */

function cancelChanges() {
  Object.entries(origValues).forEach(([id, val]) => {
    const el = document.getElementById(id);
    if (el) el.value = val;
  });
  resetPasswordSection();
  toast("Changes cancelled.", "info");
}

/* ── Logged-in password change (current password + email OTP) ───────────── */
/* SECURITY: passwords and the OTP live only in the input elements. Nothing
   here writes them to storage, logs them, or sends them to another origin. */

const PW_OTP_RESEND_SECONDS = 60;
let pwRequest = null;
let pwBusy = false;
let pwCooldownTimer = null;
let pwCooldownUntil = 0;

const pwEl = id => document.getElementById(id);

function maskEmail(email) {
  const value = String(email || "").trim();
  const at = value.lastIndexOf("@");
  if (at <= 0) return "your school email";
  return `${value.charAt(0)}***${value.slice(at)}`;
}

function passwordFormState() {
  const current = pwEl("currentPw").value;
  const next    = pwEl("newPw").value;
  const confirm = pwEl("confirmPw").value;
  let message = "";

  if (!current || !next || !confirm) {
    message = "Fill in all three password fields.";
  } else if (next.length < 8) {
    message = "New password must be at least 8 characters.";
  } else if (!/[A-Za-z]/.test(next) || !/\d/.test(next)) {
    message = "New password must mix letters and numbers.";
  } else if (confirm !== next) {
    message = "New passwords do not match.";
  } else if (next === current) {
    message = "New password must differ from your current password.";
  }

  return { valid: message === "", current, next, confirm, message };
}

function updatePasswordFormUi() {
  const state = passwordFormState();
  const requestBtn = pwEl("requestOtpBtn");
  const changeBtn = pwEl("changePasswordBtn");
  const otpArea = pwEl("otpArea");
  const hint = pwEl("pwRequirements");
  const codeReady = /^\d{6}$/.test(pwEl("otpCode").value);

  if (requestBtn) {
    requestBtn.disabled = pwBusy || !state.valid;
    requestBtn.hidden = !otpArea.hidden;
  }
  if (changeBtn) {
    changeBtn.disabled = pwBusy || otpArea.hidden || !codeReady || !state.valid;
  }
  if (hint) {
    const touched = Boolean(state.current || state.next || state.confirm);
    hint.textContent = (!touched || state.valid)
      ? "Use at least 8 characters with letters and numbers. It must differ from your current password."
      : state.message;
    hint.classList.toggle("is-error", touched && !state.valid);
  }
  updateResendButton();
}

function updateResendButton() {
  const btn = pwEl("resendOtpBtn");
  const otpArea = pwEl("otpArea");
  if (!btn || !otpArea) return;
  const remaining = Math.max(0, Math.ceil((pwCooldownUntil - Date.now()) / 1000));
  if (!otpArea.hidden && remaining > 0) {
    btn.disabled = true;
    btn.textContent = `Resend code (${remaining}s)`;
    return;
  }
  btn.disabled = pwBusy || otpArea.hidden;
  btn.textContent = "Resend code";
}

function stopCooldown() {
  if (pwCooldownTimer) {
    window.clearInterval(pwCooldownTimer);
    pwCooldownTimer = null;
  }
  pwCooldownUntil = 0;
  updateResendButton();
}

function startCooldown(seconds) {
  stopCooldown();
  const total = Number.isFinite(Number(seconds)) && Number(seconds) > 0
    ? Math.ceil(Number(seconds))
    : PW_OTP_RESEND_SECONDS;
  pwCooldownUntil = Date.now() + total * 1000;
  updateResendButton();
  pwCooldownTimer = window.setInterval(() => {
    if (Date.now() >= pwCooldownUntil) {
      stopCooldown();
      return;
    }
    updateResendButton();
  }, 1000);
}

function setPwStatus(message, type = "info") {
  const el = pwEl("pwStatus");
  if (!el) return;
  el.textContent = message || "";
  el.hidden = !message;
  el.classList.toggle("is-error", type === "error");
  el.classList.toggle("is-success", type === "success");
}

function clearPwStatus() { setPwStatus(""); }

function setCurrentPwError(message) {
  const el = pwEl("currentPwError");
  if (!el) return;
  el.textContent = message || "";
  el.hidden = !message;
}

function clearCurrentPwError() { setCurrentPwError(""); }

function setOtpError(message) {
  const el = pwEl("otpError");
  if (!el) return;
  el.textContent = message || "";
  el.hidden = !message;
}

function clearOtpError() { setOtpError(""); }

function showOtpArea() {
  const area = pwEl("otpArea");
  if (!area) return;
  area.hidden = false;
  pwEl("otpSentText").textContent =
    `We sent a 6-digit code to ${maskEmail(currentUser && currentUser.email)}`;
  updatePasswordFormUi();
}

function hideOtpArea() {
  const area = pwEl("otpArea");
  if (!area) return;
  area.hidden = true;
  pwEl("otpCode").value = "";
  clearOtpError();
  stopCooldown();
  updatePasswordFormUi();
}

function resetPasswordSection() {
  cancelPwRequest();
  stopCooldown();
  ["currentPw", "newPw", "confirmPw", "otpCode"].forEach(id => {
    const el = pwEl(id);
    if (el) el.value = "";
  });
  checkStrength("");
  clearCurrentPwError();
  clearOtpError();
  clearPwStatus();
  const area = pwEl("otpArea");
  if (area) area.hidden = true;
  const requestBtn = pwEl("requestOtpBtn");
  if (requestBtn) {
    requestBtn.hidden = false;
    requestBtn.textContent = "Request OTP";
  }
  const changeBtn = pwEl("changePasswordBtn");
  if (changeBtn) changeBtn.textContent = "Change password";
  pwBusy = false;
  updatePasswordFormUi();
}

function cancelPwRequest() {
  if (pwRequest) {
    try { pwRequest.abort(); } catch { /* already finished */ }
    pwRequest = null;
  }
  pwBusy = false;
}

function beginPwRequest() {
  cancelPwRequest();
  stopCooldown();
  pwBusy = true;
  pwRequest = new AbortController();
  updatePasswordFormUi();
  return pwRequest;
}

function endPwRequest(controller) {
  if (pwRequest !== controller) return;
  pwRequest = null;
  pwBusy = false;
  updatePasswordFormUi();
}

function retrySeconds(error) {
  const raw = error && (error.retryAfterSeconds ?? error.retryAfter);
  const seconds = Number(raw);
  return Number.isFinite(seconds) && seconds > 0
    ? Math.ceil(seconds)
    : PW_OTP_RESEND_SECONDS;
}

function rateLimitMessage(seconds) {
  return `Too many requests. Please wait ${seconds} second${seconds === 1 ? "" : "s"} and try again.`;
}

function handleOtpRequestError(error) {
  if (error.reason === "password_incorrect") {
    setCurrentPwError(error.message || "Current password is incorrect.");
    pwEl("currentPw").focus();
    return;
  }
  if (error.status === 429) {
    const wait = retrySeconds(error);
    if (error.reason === "otp_cooldown" && !pwEl("otpArea").hidden) {
      startCooldown(wait);
      setPwStatus(
        `Please wait ${wait} second${wait === 1 ? "" : "s"} before requesting another code.`,
        "error"
      );
    } else {
      setPwStatus(rateLimitMessage(wait), "error");
    }
    return;
  }
  setPwStatus(error.message || "Could not send the verification code.", "error");
}

async function requestChangePasswordOtp() {
  const state = passwordFormState();
  if (!state.valid) {
    setPwStatus(state.message, "error");
    return;
  }

  clearCurrentPwError();
  clearPwStatus();
  const controller = beginPwRequest();
  const requestBtn = pwEl("requestOtpBtn");
  requestBtn.textContent = "Sending…";

  try {
    await apiRequestChangePasswordOtp(state.current, controller.signal);
    if (controller.signal.aborted) return;
    pwEl("otpCode").value = "";
    clearOtpError();
    showOtpArea();
    startCooldown(PW_OTP_RESEND_SECONDS);
    updatePasswordFormUi();
    pwEl("otpCode").focus();
  } catch (error) {
    if (error.name === "AbortError" || controller.signal.aborted) return;
    handleOtpRequestError(error);
  } finally {
    if (pwRequest === controller) {
      requestBtn.textContent = "Request OTP";
      endPwRequest(controller);
    }
  }
}

function handleChangePasswordError(error) {
  if (error.reason === "password_incorrect") {
    setCurrentPwError(error.message || "Current password is incorrect.");
    pwEl("currentPw").focus();
    return;
  }
  if (error.reason === "otp_required" || error.reason === "otp_invalid") {
    setOtpError(error.message || (error.reason === "otp_required"
      ? "Enter the 6-digit code we emailed you."
      : "That code is incorrect."));
    pwEl("otpCode").focus();
    return;
  }
  if (error.reason === "otp_expired" || error.reason === "otp_too_many_attempts") {
    hideOtpArea();
    setPwStatus(
      error.reason === "otp_expired"
        ? "That code has expired. Request a new one."
        : "Too many incorrect attempts. Request a new code.",
      "error"
    );
    pwEl("requestOtpBtn").focus();
    return;
  }
  if (error.reason === "passwords_must_differ") {
    setPwStatus(
      error.message || "New password must differ from your current password.",
      "error"
    );
    pwEl("newPw").focus();
    return;
  }
  if (error.status === 429 || error.reason === "too_many_attempts") {
    setPwStatus(rateLimitMessage(retrySeconds(error)), "error");
    return;
  }
  setPwStatus(error.message || "Could not change your password.", "error");
}

async function submitPasswordChange() {
  const state = passwordFormState();
  const otp = pwEl("otpCode").value.trim();
  if (!state.valid) {
    setPwStatus(state.message, "error");
    return;
  }
  if (!/^\d{6}$/.test(otp)) {
    setOtpError("Enter the 6-digit code we emailed you.");
    pwEl("otpCode").focus();
    return;
  }

  clearCurrentPwError();
  clearOtpError();
  clearPwStatus();
  const controller = beginPwRequest();
  const changeBtn = pwEl("changePasswordBtn");
  changeBtn.textContent = "Changing…";

  try {
    await apiChangePassword(state.current, state.next, otp, controller.signal);
    if (controller.signal.aborted) return;
    resetPasswordSection();
    setPwStatus("Your password has been changed. You are still signed in.", "success");
    toast("Password changed successfully.", "success");
    pwEl("currentPw").focus();
  } catch (error) {
    if (error.name === "AbortError" || controller.signal.aborted) return;
    handleChangePasswordError(error);
  } finally {
    if (pwRequest === controller) {
      changeBtn.textContent = "Change password";
      endPwRequest(controller);
    }
  }
}

function teardownPasswordChange() {
  cancelPwRequest();
  stopCooldown();
}

function initPasswordChange() {
  ["currentPw", "newPw", "confirmPw"].forEach(id => {
    const el = pwEl(id);
    if (!el) return;
    el.addEventListener("input", () => {
      if (id === "currentPw") clearCurrentPwError();
      updatePasswordFormUi();
    });
  });

  const otp = pwEl("otpCode");
  if (otp) {
    otp.addEventListener("input", () => {
      const digits = otp.value.replace(/\D/g, "").slice(0, 6);
      if (otp.value !== digits) otp.value = digits;
      clearOtpError();
      updatePasswordFormUi();
    });
  }

  pwEl("requestOtpBtn")?.addEventListener("click", requestChangePasswordOtp);
  pwEl("resendOtpBtn")?.addEventListener("click", requestChangePasswordOtp);
  pwEl("changePasswordBtn")?.addEventListener("click", submitPasswordChange);

  window.addEventListener("pagehide", teardownPasswordChange);
  window.addEventListener("beforeunload", teardownPasswordChange);
  window.addEventListener("ipeek:session-ended", () => {
    teardownPasswordChange();
    resetPasswordSection();
  });

  updatePasswordFormUi();
  updateResendButton();
}

initPasswordChange();
async function loadProfileColleges() {
  const select = document.getElementById("department");
  const status = document.getElementById("departmentStatus");
  const retry = document.getElementById("departmentRetry");
  select.disabled = true; retry.hidden = true;
  status.textContent = "Loading colleges...";
  try {
    const colleges = await apiColleges();
    select.replaceChildren(new Option("No college selected", ""));
    colleges.forEach(c => select.add(new Option(`${c.code} — ${c.name}`, c.name)));
    const stored = currentUser.department || "";
    // Preserve legacy values until the user explicitly chooses a canonical college.
    if (stored && !colleges.some(c => c.name === stored)) select.add(new Option(stored, stored));
    select.value = stored; origValues.department = stored;
    select.disabled = currentUser.role === "librarian";
    status.textContent = currentUser.role === "librarian" ? "Librarians are not tied to a college." : "";
  } catch (error) { status.textContent = error.message; retry.hidden = false; }
}
