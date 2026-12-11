//! Where the Govee account sign-in stands, and the hand-off of a verification
//! code from the web page to the task that signs in.
//!
//! The code is held only until that task takes it. It is never logged or
//! written to disk, and the status the web page reads does not include it.

use crate::undoc_api::TwoFactorPrompt;
use serde::Serialize;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};
use tokio::sync::Notify;

/// How soon another verification email may be asked for. A new code makes the
/// previous one useless, and Govee limits how often it sends them.
pub const RESEND_COOLDOWN: Duration = Duration::from_secs(60);

/// How long after a code was sent to Govee the next one is taken, by how many
/// were sent since the last completed sign-in. Each code is a login at Govee
/// with the user's account, and the page that takes them has no password, so
/// a program on the local network must not be able to try them in a loop.
const FIRST_CODE_GAP: Duration = Duration::from_secs(5);
pub const LONGEST_CODE_GAP: Duration = Duration::from_secs(60);

fn code_gap(codes_tried: u32) -> Duration {
    let Some(doublings) = codes_tried.checked_sub(1) else {
        return Duration::ZERO;
    };
    2u32.checked_pow(doublings)
        .and_then(|factor| FIRST_CODE_GAP.checked_mul(factor))
        .map_or(LONGEST_CODE_GAP, |gap| gap.min(LONGEST_CODE_GAP))
}

/// Rounded up, so that zero means the wait is over
fn whole_seconds_left(wait: Duration, since: Option<Instant>) -> u64 {
    since
        .and_then(|at| wait.checked_sub(at.elapsed()))
        .map_or(0, |left| {
            left.as_secs() + u64::from(left.subsec_nanos() > 0)
        })
}

/// Longer than any code Govee sends, and short enough to refuse junk
const MAX_CODE_CHARS: usize = 32;

#[derive(Serialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum LoginPhase {
    /// No account email and password were given
    #[default]
    NotConfigured,
    SigningIn,
    /// Govee wants a verification code, and the sign-in waits for one
    CodeRequired,
    /// The sign-in could not be completed, and is tried again before long
    Retrying,
    SignedIn,
}

/// What the web page is told. It holds nothing secret.
#[derive(Serialize, Clone, Copy, Debug, PartialEq, Eq)]
pub struct LoginStatus {
    pub state: LoginPhase,
    /// Why a code is asked for; only with `code_required`
    pub prompt: Option<TwoFactorPrompt>,
    /// Seconds until another email may be asked for
    pub resend_in: u64,
    /// Seconds until another code is taken
    pub submit_in: u64,
}

/// What the person at the web page asked for
pub enum LoginAction {
    Code(String),
    Resend,
}

#[derive(Debug, PartialEq, Eq, thiserror::Error)]
pub enum LoginRefusal {
    #[error("Govee is not asking for a verification code right now")]
    NotWaiting,
    #[error("that is not a verification code")]
    NotACode,
    #[error("another code can be requested in {0} seconds")]
    TooSoon(u64),
    #[error("another code can be tried in {0} seconds")]
    TryLater(u64),
}

#[derive(Default)]
struct Inner {
    phase: LoginPhase,
    prompt: Option<TwoFactorPrompt>,
    pending: Option<LoginAction>,
    code_requested_at: Option<Instant>,
    /// Codes passed on to Govee since the last completed sign-in, and when
    /// the last of them was
    codes_tried: u32,
    code_tried_at: Option<Instant>,
    /// Whether the sign-in is worth trying again before long: see
    /// [`AccountLogin::retrying`]
    retry_soon: bool,
}

impl Inner {
    fn resend_in(&self) -> u64 {
        whole_seconds_left(RESEND_COOLDOWN, self.code_requested_at)
    }

    fn submit_in(&self) -> u64 {
        whole_seconds_left(code_gap(self.codes_tried), self.code_tried_at)
    }
}

#[derive(Default)]
pub struct AccountLogin {
    inner: Mutex<Inner>,
    wake: Notify,
}

impl AccountLogin {
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn status(&self) -> LoginStatus {
        let inner = self.lock();
        LoginStatus {
            state: inner.phase,
            prompt: inner.prompt,
            resend_in: inner.resend_in(),
            submit_in: inner.submit_in(),
        }
    }

    pub fn signing_in(&self) {
        let mut inner = self.lock();
        inner.phase = LoginPhase::SigningIn;
        inner.prompt = None;
    }

    /// The sign-in could not be completed. `after_a_code` says that the
    /// user had just entered one, which earns a single early retry: someone
    /// may be waiting at the web page. Any other failure, such as a changed
    /// password, keeps the usual pace, as each try is a login at Govee.
    pub fn retrying(&self, after_a_code: bool) {
        let mut inner = self.lock();
        inner.phase = LoginPhase::Retrying;
        inner.prompt = None;
        inner.pending = None;
        inner.retry_soon = after_a_code;
    }

    /// Whether to try again early. True at most once per entered code.
    pub fn take_retry_soon(&self) -> bool {
        std::mem::take(&mut self.lock().retry_soon)
    }

    pub fn signed_in(&self) {
        let mut inner = self.lock();
        inner.phase = LoginPhase::SignedIn;
        inner.prompt = None;
        inner.pending = None;
        inner.codes_tried = 0;
        inner.code_tried_at = None;
    }

    /// Govee wants a code. Anything the page sent before now was for an
    /// earlier request, so it is dropped.
    pub fn code_required(&self, prompt: TwoFactorPrompt) {
        let mut inner = self.lock();
        inner.phase = LoginPhase::CodeRequired;
        inner.prompt = Some(prompt);
        inner.pending = None;
        if prompt == TwoFactorPrompt::CodeSent {
            inner.code_requested_at = Some(Instant::now());
        }
    }

    /// The outcome of asking Govee for another email. Unlike
    /// [`Self::code_required`] this keeps a code that the page sent meanwhile:
    /// it was accepted, so it has to be tried.
    pub fn resend_finished(&self, sent: bool) {
        let mut inner = self.lock();
        if sent {
            inner.code_requested_at = Some(Instant::now());
        } else {
            // Nothing went out, so there is nothing to wait for
            inner.code_requested_at = None;
        }
        if inner.phase == LoginPhase::CodeRequired {
            inner.prompt = Some(if sent {
                TwoFactorPrompt::CodeSent
            } else {
                TwoFactorPrompt::CodeNotSent
            });
        }
    }

    /// Called by the web page with the code from the email
    pub fn submit_code(&self, code: &str) -> Result<(), LoginRefusal> {
        // A code copied from an email can come with spaces, a hyphen between
        // its halves, or characters that cannot be seen
        let code: String = code
            .chars()
            .filter(|c| !c.is_whitespace() && !matches!(c, '-' | '\u{200b}' | '\u{feff}'))
            .collect();
        if code.is_empty()
            || code.chars().count() > MAX_CODE_CHARS
            || !code.chars().all(|c| c.is_ascii_alphanumeric())
        {
            return Err(LoginRefusal::NotACode);
        }
        let mut inner = self.lock();
        if inner.phase != LoginPhase::CodeRequired {
            return Err(LoginRefusal::NotWaiting);
        }
        match inner.submit_in() {
            0 => {}
            seconds => return Err(LoginRefusal::TryLater(seconds)),
        }
        inner.codes_tried = inner.codes_tried.saturating_add(1);
        inner.code_tried_at = Some(Instant::now());
        inner.phase = LoginPhase::SigningIn;
        inner.prompt = None;
        inner.pending = Some(LoginAction::Code(code));
        drop(inner);
        self.wake.notify_one();
        Ok(())
    }

    /// Called by the web page to have Govee send another email
    pub fn request_resend(&self) -> Result<(), LoginRefusal> {
        let mut inner = self.lock();
        if inner.phase != LoginPhase::CodeRequired {
            return Err(LoginRefusal::NotWaiting);
        }
        match inner.resend_in() {
            0 => {}
            seconds => return Err(LoginRefusal::TooSoon(seconds)),
        }
        // Claimed now, so that a second press does not send a second email
        inner.code_requested_at = Some(Instant::now());
        inner.pending = Some(LoginAction::Resend);
        drop(inner);
        self.wake.notify_one();
        Ok(())
    }

    /// Makes the last code look as if it was sent this long ago
    #[cfg(test)]
    pub(crate) fn age_last_code_for_test(&self, by: Duration) {
        let mut inner = self.lock();
        inner.code_tried_at = inner.code_tried_at.and_then(|at| at.checked_sub(by));
    }

    /// Waits for the web page to send a code or ask for another email
    pub async fn wait_for_action(&self) -> LoginAction {
        loop {
            if let Some(action) = self.lock().pending.take() {
                return action;
            }
            self.wake.notified().await;
        }
    }
}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn nothing_is_accepted_until_govee_asks() {
        let login = AccountLogin::default();
        assert_eq!(login.status().state, LoginPhase::NotConfigured);
        assert_eq!(login.submit_code("123456"), Err(LoginRefusal::NotWaiting));
        assert_eq!(login.request_resend(), Err(LoginRefusal::NotWaiting));

        login.signed_in();
        assert_eq!(login.submit_code("123456"), Err(LoginRefusal::NotWaiting));
    }

    #[tokio::test]
    async fn a_code_reaches_the_waiting_sign_in() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        assert_eq!(
            login.status(),
            LoginStatus {
                state: LoginPhase::CodeRequired,
                prompt: Some(TwoFactorPrompt::CodeSent),
                resend_in: RESEND_COOLDOWN.as_secs(),
                submit_in: 0,
            }
        );

        login.submit_code(" 123456\n").unwrap();
        assert_eq!(login.status().state, LoginPhase::SigningIn);
        match login.wait_for_action().await {
            LoginAction::Code(code) => assert_eq!(code, "123456"),
            LoginAction::Resend => panic!("expected the code"),
        }
        // Taken once, and not accepted twice
        assert_eq!(login.submit_code("123456"), Err(LoginRefusal::NotWaiting));
    }

    #[test]
    fn junk_is_not_a_code() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        for junk in ["", "   ", "-", "<script>", &"1".repeat(33), "kód"] {
            assert_eq!(login.submit_code(junk), Err(LoginRefusal::NotACode));
        }
        assert_eq!(login.status().state, LoginPhase::CodeRequired);
    }

    #[tokio::test]
    async fn another_email_waits_for_the_cooldown() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        assert!(matches!(
            login.request_resend(),
            Err(LoginRefusal::TooSoon(_))
        ));

        // No email went out, so asking again is allowed at once, but only once
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeNotSent);
        assert_eq!(login.status().resend_in, 0);
        login.request_resend().unwrap();
        assert!(matches!(
            login.request_resend(),
            Err(LoginRefusal::TooSoon(_))
        ));
        assert!(matches!(login.wait_for_action().await, LoginAction::Resend));
    }

    #[tokio::test]
    async fn a_new_prompt_drops_what_was_sent_before() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeNotSent);
        login.request_resend().unwrap();
        login.code_required(TwoFactorPrompt::CodeRejected);

        let waited = tokio::time::timeout(Duration::from_millis(50), login.wait_for_action()).await;
        assert!(waited.is_err(), "nothing should be pending");
    }

    #[tokio::test]
    async fn a_code_is_taken_as_it_was_pasted() {
        for pasted in ["123 456", "123-456", "\u{feff}123456\u{200b}", " 123456 \n"] {
            let login = AccountLogin::default();
            login.code_required(TwoFactorPrompt::CodeSent);
            login.submit_code(pasted).unwrap();
            match login.wait_for_action().await {
                LoginAction::Code(code) => assert_eq!(code, "123456", "{pasted:?}"),
                LoginAction::Resend => panic!("expected the code"),
            }
        }
    }

    /// A second browser tab can send the code while the first one's request
    /// for another email is still on its way to Govee
    #[tokio::test]
    async fn a_code_sent_during_a_resend_is_kept() {
        for sent in [true, false] {
            let login = AccountLogin::default();
            login.code_required(TwoFactorPrompt::CodeNotSent);
            login.request_resend().unwrap();
            assert!(matches!(login.wait_for_action().await, LoginAction::Resend));

            login.submit_code("123456").unwrap();
            login.resend_finished(sent);

            assert_eq!(login.status().state, LoginPhase::SigningIn);
            match login.wait_for_action().await {
                LoginAction::Code(code) => assert_eq!(code, "123456"),
                LoginAction::Resend => panic!("expected the code"),
            }
        }
    }

    #[test]
    fn a_failed_resend_can_be_repeated_at_once() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeNotSent);
        login.request_resend().unwrap();
        login.resend_finished(false);
        assert_eq!(
            login.status(),
            LoginStatus {
                state: LoginPhase::CodeRequired,
                prompt: Some(TwoFactorPrompt::CodeNotSent),
                resend_in: 0,
                submit_in: 0,
            }
        );

        login.request_resend().unwrap();
        login.resend_finished(true);
        assert_eq!(login.status().prompt, Some(TwoFactorPrompt::CodeSent));
        assert_eq!(login.status().resend_in, RESEND_COOLDOWN.as_secs());
    }

    #[test]
    fn the_gap_between_codes_grows_to_a_minute() {
        let gaps: Vec<u64> = [0, 1, 2, 3, 4, 5, 6, 40, u32::MAX]
            .into_iter()
            .map(|tried| code_gap(tried).as_secs())
            .collect();
        assert_eq!(gaps, [0, 5, 10, 20, 40, 60, 60, 60, 60]);
    }

    /// As a program on the local network would, with no password to stop it
    #[test]
    fn another_code_waits_after_each_one_tried() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        assert_eq!(login.status().submit_in, 0);
        login.submit_code("111111").unwrap();

        let mut waits = vec![];
        for _ in 0..5 {
            login.code_required(TwoFactorPrompt::CodeRejected);
            let wait = login.status().submit_in;
            assert_eq!(
                login.submit_code("222222"),
                Err(LoginRefusal::TryLater(wait))
            );
            // Refused, so it did not reach Govee and is not counted
            assert_eq!(login.status().state, LoginPhase::CodeRequired);
            assert_eq!(login.status().submit_in, wait);

            // One second short of the wait is still too soon
            login.age_last_code_for_test(Duration::from_secs(wait - 1));
            assert_eq!(login.submit_code("222222"), Err(LoginRefusal::TryLater(1)));
            login.age_last_code_for_test(Duration::from_secs(1));
            login.submit_code("222222").unwrap();
            waits.push(wait);
        }
        assert_eq!(waits, [5, 10, 20, 40, 60]);

        // Another email does not start the count again
        login.code_required(TwoFactorPrompt::CodeSent);
        login.resend_finished(true);
        assert_eq!(login.status().submit_in, LONGEST_CODE_GAP.as_secs());
    }

    #[test]
    fn a_completed_sign_in_ends_the_wait_between_codes() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        login.submit_code("111111").unwrap();
        login.signed_in();

        login.code_required(TwoFactorPrompt::CodeSent);
        assert_eq!(login.status().submit_in, 0);
        login.submit_code("222222").unwrap();
    }

    #[test]
    fn junk_does_not_count_as_a_code_tried() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeSent);
        for _ in 0..10 {
            assert_eq!(login.submit_code("<script>"), Err(LoginRefusal::NotACode));
        }
        assert_eq!(login.status().submit_in, 0);
        login.submit_code("123456").unwrap();
    }

    #[test]
    fn the_status_holds_no_code() {
        let login = AccountLogin::default();
        login.code_required(TwoFactorPrompt::CodeRejected);
        login.submit_code("987654").unwrap();
        let json = serde_json::to_string(&login.status()).unwrap();
        assert_eq!(
            json,
            r#"{"state":"signing_in","prompt":null,"resend_in":0,"submit_in":5}"#
        );
    }
}
