#!/usr/bin/env python3
"""Запуск SparkOS:  ./sparkos  (или python3 sparkos_launch.py)

--download-model  скачать рекомендованную модель и выйти. Нужно первой
                  загрузке: модель в образ не входит (весит ~1 ГБ).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _download_default_model() -> int:
    """Скачивает рекомендованную модель, дожидаясь конца. 0 — успех.

    Отдельная точка входа нужна потому, что обычно скачивание запускается
    из веб-интерфейса и идёт фоном. При первой загрузке интерфейса ещё нет,
    и ждать надо здесь — иначе oobe объявит «готово» раньше времени, и
    человек увидит чат, который не отвечает и не объясняет почему.
    """
    from sparkos import config, models

    default = "qwen2.5-1.5b" if "qwen2.5-1.5b" in config.MODEL_REGISTRY \
        else next(iter(config.MODEL_REGISTRY), None)
    if default is None:
        print("нет списка моделей")
        return 1

    f = models._file_for(default)
    if f.exists():
        print(f"модель уже на месте: {f}")
        return 0

    dl_id = models.start_download(default)["download_id"]
    last = -1
    while True:
        st = models.progress(dl_id)
        if st.get("error"):
            print(f"ошибка скачивания: {st['error']}")
            return 1
        if st.get("done"):
            print(f"готово: {f}")
            return 0
        pct = int(100 * (st.get("downloaded") or 0) / max(1, st.get("total") or 1))
        if pct != last:
            print(f"  {pct}%", flush=True)
            last = pct
        time.sleep(2)


if __name__ == "__main__":
    if "--download-model" in sys.argv:
        # The model fetcher is a background writer to SPARKOS_HOME. Share the
        # same guard as the server so offline backup/restore cannot race it.
        from sparkos import config, data_backup
        writer_guard = data_backup._acquire_server_guard(config.DATA_DIR)
        try:
            raise SystemExit(_download_default_model())
        finally:
            data_backup._release_operation_lock(writer_guard)

    from sparkos.shell import main
    main()
