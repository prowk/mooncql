///|
pub(all) struct RetryPolicy {
  max_attempts : Int32
  delay_ms : Int32
}

///|
pub fn RetryPolicy::new(
  max_attempts~ : Int32 = 3,
  delay_ms~ : Int32 = 10,
) -> RetryPolicy {
  { max_attempts, delay_ms, }
}

///|
fn RetryPolicy::validate(self : RetryPolicy) -> Unit raise DriverError {
  validate_range("retry.max_attempts", self.max_attempts, 1, 64)
  validate_range("retry.delay_ms", self.delay_ms, 0, 2147483647)
}

///|
pub(all) struct AttemptFailure {
  attempt : Int32
  endpoint : Endpoint?
  error : Error
  may_have_been_sent : Bool
  execution_info : ExecutionInfo?
}

///|
pub(all) suberror RetryExhausted {
  RetryExhausted(Array[AttemptFailure])
}

///|
priv suberror RetryPauseFinished

///|
// 仅本地额度或尚未发送的排队失败；不能据此判定 socket 已损坏。
fn local_admission_failure(error : Error) -> Bool {
  match error {
    Overloaded(RequestTooLarge) | SessionOverloaded(RequestTooLarge) => false
    Overloaded(_) | SessionOverloaded(_) => true
    TimedOut(info) =>
      !info.may_have_been_sent &&
      (info.phase == WaitingSlot || info.phase == WaitingWriteLock)
    ExecutionError(cause, _) => local_admission_failure(cause)
    _ => false
  }
}

///|
async fn Session::retry_pause(self : Session, milliseconds : Int32) -> Unit {
  if self.closed {
    raise Closed
  }
  if milliseconds == 0 {
    return
  }
  // 关闭时唤醒退避等待，不能让 Session.close 等待整个重试延迟。
  @async.with_timeout(
    milliseconds,
    () => {
      while !self.closed {
        self.changed.wait()
      }
      raise Closed
    },
    error=RetryPauseFinished,
  ) catch {
    RetryPauseFinished => ()
    error => raise error
  }
}

///|
fn retryable(error : Error) -> Bool {
  match error {
    Closed | HeartbeatFailed | @io.ReaderClosed | @os_error.OSError(_, ..) =>
      true
    TimedOut(info) => info.scope == Execution || info.scope == Queue
    Overloaded(InFlightLimit | ByteLimit | WaitingQueueFull | WaitingBytesFull)
    | SessionOverloaded(
      InFlightLimit
      | ByteLimit
      | WaitingQueueFull
      | WaitingBytesFull,
    ) => true
    Server(server) =>
      match server.detail {
        Unavailable(_, _, _)
        | ReadTimeout(_, _, _, _)
        | ReadFailure(_, _, _, _, _) => true
        WriteTimeout(_, _, _, kind, _) | WriteFailure(_, _, _, _, kind) =>
          kind == "SIMPLE"
        _ => server.code == 0x1001 || server.code == 0x1002
      }
    _ => false
  }
}

///|
fn possibly_sent(error : Error, endpoint : Endpoint?) -> Bool {
  match error {
    TimedOut(info) => info.may_have_been_sent
    Overloaded(_) | SessionOverloaded(_) | Configuration(_) => false
    _ => endpoint is Some(_)
  }
}

///|
async fn[T] Session::execute_retry(
  self : Session,
  deadline : Deadline,
  bytes : Int64,
  idempotent : Bool,
  policy : RetryPolicy,
  hint : RoutingHint?,
  action : async (Connection) -> T,
  complete? : (T, Array[AttemptFailure]) -> T,
  backoff? : RetryBackoff,
) -> T {
  policy.validate()
  let enabled = idempotent && policy.max_attempts > 1
  let failures = []
  let mut any_sent = false
  let attempted = []
  for attempt = 1; ; attempt = attempt + 1 {
    let mut pause_ms = policy.delay_ms
    let mut endpoint = None
    let outcome = try {
      let connection = self.select(deadline, bytes, hint?, attempted~)
      attempted.push("\{connection.config.host}:\{connection.config.port}")
      endpoint = Some(
        Endpoint::new(host=connection.config.host, port=connection.config.port),
      )
      if attempt > 1 && self.config.connection.metrics is Some(metrics) {
        metrics.operations.retry_attempts += 1L
        metrics.emit_diagnostic(RetryStarted(endpoint.unwrap(), attempt))
      }
      Ok(action(connection))
    } catch {
      error => Err(error)
    }
    match outcome {
      Ok(value) =>
        return match complete {
          Some(complete) => complete(value, failures)
          None => value
        }
      Err(error) => {
        if !enabled {
          raise error
        }
        let (cause, info) = match error {
          ExecutionError(cause, info) => (cause, Some(info))
          _ => (error, None)
        }
        let sent = possibly_sent(cause, endpoint)
        any_sent = any_sent || sent
        failures.push({
          attempt,
          endpoint,
          error: cause,
          may_have_been_sent: sent,
          execution_info: info,
        })
        if attempt >= policy.max_attempts || !retryable(cause) || self.closed {
          raise RetryExhausted(failures)
        }
        if backoff is Some(backoff) {
          pause_ms = backoff.delay(cause, attempt, self.retry_random.double())
        }
      }
    }
    // 重试等待本身也消耗原预算，不延长总截止时间。
    let observation = match self.config.connection.metrics {
      Some(metrics) => Some(WaitObservation::new(metrics, Retry, 0L))
      None => None
    }
    defer (if observation is Some(observation) { observation.finish() })
    let pause = try {
      timed(
        deadline.remaining_ms(),
        Operation,
        { phase: WaitingRetry, sent: any_sent, },
        () => self.retry_pause(pause_ms),
      )
      None
    } catch {
      error => Some(error)
    }
    if observation is Some(observation) {
      observation.outcome = match pause {
        Some(error) => request_outcome(error)
        None => Succeeded
      }
      observation.finish()
    }
    if pause is Some(error) {
      failures.push({
        attempt: attempt + 1,
        endpoint: None,
        error,
        may_have_been_sent: any_sent,
        execution_info: None,
      })
      raise RetryExhausted(failures)
    }
  }
}
