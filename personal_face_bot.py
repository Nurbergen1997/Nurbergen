import logging
import io
import os  # <--- добавили
from typing import List

import pandas as pd
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==== ТЕПЕРЬ ТОКЕН БЕРЁМ ИЗ СЕКРЕТА REPLIT ====
BOT_TOKEN = os.environ.get("BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError(
        "❌ Не задан BOT_TOKEN. "
        "В Replit зайди в Secrets/Environment variables и создай переменную BOT_TOKEN с токеном бота."
    )

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


REQUIRED_COLUMNS_PERSONAL: List[str] = [
    "ID персонала",
    "ИИН",
    "Фамилия",
    "Имя",
    "Отчество",
    "Текущий статус сотрудника [6977]",
    "Должность [6649]",
]

HIK_REQUIRED_COLUMNS: List[str] = [
    "UserID",
    "HasFace",
]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "👋 Привет!\n\n"
        "1️⃣ Сначала отправь файл Персонал (CSV/Excel из NOBD) — я сделаю отфильтрованный файл.\n"
        "2️⃣ Потом отправь файл hik_users_*.csv — я выполню сверку HasFace."
    )
    if update.message:
        await update.message.reply_text(text)


def load_dataframe(file_bytes: bytes, filename: str) -> pd.DataFrame:
    filename_lower = filename.lower()

    if filename_lower.endswith(".xlsx") or filename_lower.endswith(".xls"):
        return pd.read_excel(io.BytesIO(file_bytes), dtype=str, engine="openpyxl")

    if filename_lower.endswith(".csv"):
        # Персонал чаще всего UTF-16 + табуляция
        try:
            df = pd.read_csv(io.BytesIO(file_bytes), sep="\t", dtype=str, encoding="utf-16")
            logger.info("CSV прочитан как UTF-16 + табуляция")
            return df
        except Exception as e:
            logger.warning("UTF-16 не подошёл: %s", e)

        combos = [
            ("utf-8-sig", ","),
            ("utf-8-sig", ";"),
            ("cp1251", ","),
            ("cp1251", ";"),
            ("latin1", ","),
            ("latin1", ";"),
        ]

        best_df = None
        best_cols = 0

        for enc, sep in combos:
            try:
                df_try = pd.read_csv(io.BytesIO(file_bytes), sep=sep, dtype=str, encoding=enc)
                if df_try.shape[1] > best_cols:
                    best_cols = df_try.shape[1]
                    best_df = df_try
            except Exception:
                continue

        if best_df is not None:
            return best_df

        raise ValueError("Не удалось распознать разделитель / кодировку CSV.")

    raise ValueError("Поддерживаются только CSV и Excel.")


def normalize_id_series(s: pd.Series) -> pd.Series:
    s = s.astype(str)
    s = s.str.strip()
    s = s.str.replace(".0", "", regex=False)
    return s


def filter_personal_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    missing = [col for col in REQUIRED_COLUMNS_PERSONAL if col not in df.columns]
    if missing:
        raise KeyError("В файле Персонал нет колонок: " + ", ".join(missing))

    filtered = df[REQUIRED_COLUMNS_PERSONAL].copy()

    if "ИИН" in filtered.columns:
        filtered["ИИН"] = filtered["ИИН"].astype(str)
        filtered["ИИН"] = filtered["ИИН"].str.replace('="', "", regex=False)
        filtered["ИИН"] = filtered["ИИН"].str.replace('"', "", regex=False)
        filtered["ИИН"] = filtered["ИИН"].str.strip()
        filtered.loc[filtered["ИИН"].str.lower() == "nan", "ИИН"] = ""

    filtered["ID персонала"] = normalize_id_series(filtered["ID персонала"])
    filtered = filtered.dropna(how="all")

    return filtered


def filter_hik_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    missing = [col for col in HIK_REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise KeyError("В файле Hik нет колонок: " + ", ".join(missing))

    hik = df[HIK_REQUIRED_COLUMNS].copy()
    hik["UserID"] = normalize_id_series(hik["UserID"])
    hik["HasFace"] = hik["HasFace"].astype(str).str.strip()

    return hik


def compare_personal_and_hik(personal: pd.DataFrame, hik: pd.DataFrame) -> pd.DataFrame:
    personal = personal.copy()
    hik = hik.copy()

    merged = personal.merge(
        hik,
        left_on="ID персонала",
        right_on="UserID",
        how="left",
    )

    # Базовый статус по базе Персонал
    merged["Статус в базе"] = "есть в базе"

    # Комментарий по терминалу / лицу
    def make_comment(row):
        hasface = str(row.get("HasFace", "")).strip()
        if hasface.lower() == "yes":
            return "Лицо есть в терминале"
        if hasface.lower() == "no":
            return "Лица НЕТ в терминале"
        # HasFace пустой, значит в Hik нет строки
        return "Нет в терминале (нет в Hik)"

    merged["Комментарий"] = merged.apply(make_comment, axis=1)

    out_cols = REQUIRED_COLUMNS_PERSONAL + ["HasFace", "Статус в базе", "Комментарий"]
    merged_out = merged[out_cols].copy()

    # Hik-only: есть в терминале, но нет в Персонал
    hik_only = hik[~hik["UserID"].isin(personal["ID персонала"])].copy()

    if not hik_only.empty:
        extra = pd.DataFrame({
            "ID персонала": hik_only["UserID"],
            "ИИН": "",
            "Фамилия": "",
            "Имя": "",
            "Отчество": "",
            "Текущий статус сотрудника [6977]": "нет в Персонал (NOBD)",
            "Должность [6649]": "",
            "HasFace": hik_only["HasFace"],
            "Статус в базе": "нет в базе",
            "Комментарий": "Есть в терминале, НЕТ в Персонал",
        })
        final = pd.concat([merged_out, extra], ignore_index=True)
    else:
        final = merged_out

    return final


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.document:
        return

    document = message.document
    file_name = document.file_name or "file"

    await message.reply_text(f"📥 Файл получен: {file_name}\nОбрабатываю...")

    try:
        file = await document.get_file()
        file_bytes = await file.download_as_bytearray()

        df = load_dataframe(file_bytes, file_name)
        cols = set(df.columns)

        is_personal = "ID персонала" in cols
        is_hik = "UserID" in cols

        if is_personal and not is_hik:
            personal_filtered = filter_personal_dataframe(df)
            context.user_data["personal_df"] = personal_filtered

            output_buffer = io.BytesIO()
            output_filename = file_name.rsplit(".", 1)[0] + "_filtered.xlsx"

            with pd.ExcelWriter(output_buffer, engine="openpyxl") as writer:
                personal_filtered.to_excel(writer, index=False, sheet_name="Персонал_фильтр")

            output_buffer.seek(0)

            await message.reply_document(
                document=output_buffer,
                filename=output_filename,
                caption="✅ Готово! Теперь отправь файл hik_users_*.csv для сверки.",
            )
            return

        if is_hik:
            if "personal_df" not in context.user_data:
                await message.reply_text("⚠ Сначала отправь файл Персонал (NOBD).")
                return

            personal_df = context.user_data["personal_df"]
            hik_df = filter_hik_dataframe(df)
            result_df = compare_personal_and_hik(personal_df, hik_df)

            output_buffer = io.BytesIO()
            output_filename = file_name.rsplit(".", 1)[0] + "_face_compare.xlsx"

            with pd.ExcelWriter(output_buffer, engine="openpyxl") as writer:
                result_df.to_excel(writer, index=False, sheet_name="Сверка_HasFace")

            output_buffer.seek(0)

            await message.reply_document(
                document=output_buffer,
                filename=output_filename,
                caption=(
                    "✅ Сверка завершена.\n"
                    "- HasFace и комментарий по каждому сотруднику.\n"
                    "- Добавлены строки 'нет в базе' для лишних UserID из Hik."
                ),
            )
            return

        await message.reply_text(
            "⚠ Не удалось определить тип файла.\n"
            "Нужны колонки 'ID персонала' или 'UserID, HasFace'."
        )

    except Exception as e:
        logger.exception("Ошибка при обработке файла")
        await message.reply_text(f"❌ Ошибка при обработке файла:\n{e}")


def main() -> None:
    application = ApplicationBuilder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    application.run_polling()


if __name__ == "__main__":
    main()
