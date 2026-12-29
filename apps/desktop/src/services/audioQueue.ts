/**
 * Audio goes to the live socket in the order it was captured. Pieces captured while the
 * socket was opening wait in a queue; a new piece may go straight out only when the socket is
 * open and nothing is waiting, otherwise it joins the queue behind the older ones.
 */
export function offerAudio<T>(queue: T[], item: T, socketOpen: boolean, send: (item: T) => void): boolean {
  if (socketOpen && queue.length === 0) {
    send(item);
    return true;
  }
  queue.push(item);
  return false;
}

/** Send everything waiting, oldest first, removing each chunk only after send succeeds. */
export function flushAudio<T>(queue: T[], send: (item: T) => void): number {
  const total = queue.length;
  let sent = 0;
  try {
    while (sent < total) {
      send(queue[sent]!);
      sent += 1;
    }
  } finally {
    if (sent > 0) queue.splice(0, sent);
  }
  return sent;
}
