# Re: MIG-2318: what happens when the welcome notification fails

Hi Data Migration team,

Short version: a failed notification never affects your import, it is not
lost, and rerunning a batch never sends a second one.

**How it works.** When we save a new pet owner, we save a "send welcome email"
note with it, in the same step: either both are saved or neither is. A separate
job, run on a schedule, sends the emails from those notes. If the notification
service is down, the note stays and the job tries again later.

**"If that call fails, what does our tool get back?"**
The normal result: `created`, with the owner's id. Your import never waits for
the email, so there is nothing for you to retry.

**"Will the notification be lost?"**
No. It stays queued until it is sent. If it keeps failing, we stop retrying it
automatically so it doesn't hold up newer ones, but we never delete it. Once
the cause is fixed, we can resend it with one command.

**"What happens when we rerun the batch?"**
The owner comes back as `existed`, with the same id as before. A welcome email
is only queued the first time an owner is created, so reruns, even parallel
ones, never queue a second one. Corrected details update the owner but don't
trigger another email.

**One caveat.** If the notification service sends an email but its reply to us
gets lost, we will try again. We pass a unique reference so the service can
skip the repeat. If it doesn't, an owner could very occasionally get the email
twice, but never zero times.
