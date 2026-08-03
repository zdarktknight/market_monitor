function startCountdown() {
  const countdown = document.getElementById("countdown");

  if (!countdown) {
    return;
  }

  const nextRefreshAt = Number(countdown.dataset.nextRefreshAt) * 1000;

  function tick() {
    if (!nextRefreshAt) {
      countdown.textContent = "--";
      return;
    }

    const seconds = Math.max(0, Math.ceil((nextRefreshAt - Date.now()) / 1000));
    const minutes = Math.floor(seconds / 60);
    const rest = seconds % 60;
    countdown.textContent = `${minutes}:${String(rest).padStart(2, "0")}`;
  }

  tick();
  setInterval(tick, 1000);
}

startCountdown();
