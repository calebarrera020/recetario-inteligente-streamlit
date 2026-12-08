from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageOps
from sqlalchemy import bindparam, exc, text

from recipe_app.db import IMAGES_DIR, get_connection, is_postgres


IMAGE_MAX_BYTES = 4 * 1024 * 1024
IMAGE_ALLOWED_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp"}
IMAGE_FULL_MAX_SIDE = 1600
IMAGE_THUMB_MAX_SIDE = 480
IMAGE_FULL_QUALITY = 82
IMAGE_THUMB_QUALITY = 70


def _sniff_image_mime(data: bytes) -> str:
    """Detecta el tipo real por los primeros bytes, no por la extension."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _optimize_image(data: bytes) -> tuple[bytes, bytes]:
    """Reduce la foto y crea una miniatura, en WebP.

    Devuelve (imagen_completa, miniatura). La imagen original no se guarda,
    pero se conserva su contenido visible con mucha menos peso.
    """
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened)
            if image.mode not in ("RGB", "RGBA", "L"):
                image = image.convert("RGBA")
            full = image.copy()
            full.thumbnail((IMAGE_FULL_MAX_SIDE, IMAGE_FULL_MAX_SIDE), Image.LANCZOS)
            thumb = image.copy()
            thumb.thumbnail((IMAGE_THUMB_MAX_SIDE, IMAGE_THUMB_MAX_SIDE), Image.LANCZOS)
            full_buffer = io.BytesIO()
            full.save(full_buffer, format="WEBP", quality=IMAGE_FULL_QUALITY, method=4)
            thumb_buffer = io.BytesIO()
            thumb.save(thumb_buffer, format="WEBP", quality=IMAGE_THUMB_QUALITY, method=4)
    except Exception as error:  # noqa: BLE001
        raise ValueError("No se pudo procesar la imagen. Prueba con otra foto.") from error
    return full_buffer.getvalue(), thumb_buffer.getvalue()



def _safe_unlink(file_path: str) -> None:
    """Borra un archivo solo si esta dentro de data/images."""
    raw = str(file_path or "").strip()
    if not raw:
        return
    try:
        path = Path(raw).resolve()
        images_dir = IMAGES_DIR.resolve()
    except OSError:
        return
    if images_dir not in path.parents:
        return
    if path.is_file():
        path.unlink()



@dataclass
class RecipePayload:
    name: str
    description: str
    category: str
    prep_time_minutes: int
    servings: int
    difficulty: str
    notes: str
    favorite: bool
    ingredients: list[dict[str, str]]
    steps: list[str]


def row_to_dict(row) -> dict:
    return dict(row._mapping)


def rows_to_dicts(rows) -> list[dict]:
    return [row_to_dict(row) for row in rows]


def normalize_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def clean_ingredients(rows: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    cleaned = []
    for row in rows:
        quantity = str(row.get("quantity", "") or "").strip()
        name = str(row.get("ingredient_name", "") or "").strip()
        if not name:
            continue
        cleaned.append(
            {
                "ingredient_name": name,
                "ingredient_key": normalize_text(name),
                "quantity": quantity,
            }
        )
    return cleaned


def clean_steps(steps: Iterable[str]) -> list[str]:
    return [step.strip() for step in steps if str(step).strip()]


def validate_payload(payload: RecipePayload) -> None:
    if not payload.name.strip():
        raise ValueError("La receta necesita un nombre.")
    if not payload.ingredients:
        raise ValueError("Agrega al menos un ingrediente.")
    if not payload.steps:
        raise ValueError("Agrega al menos un paso de preparacion.")


def save_uploaded_images(uploaded_files: Iterable) -> list[dict[str, str]]:
    saved_images: list[dict[str, str]] = []
    for uploaded_file in uploaded_files or []:
        image_bytes = bytes(uploaded_file.getbuffer())
        name = str(getattr(uploaded_file, "name", "imagen") or "imagen")
        if not image_bytes:
            raise ValueError(f'El archivo "{name}" esta vacio.')
        if len(image_bytes) > IMAGE_MAX_BYTES:
            raise ValueError(
                f'La imagen "{name}" pesa mas de 4 MB. Reduce su tamano antes de subirla.'
            )
        mime_type = _sniff_image_mime(image_bytes)
        if mime_type not in IMAGE_ALLOWED_MIME:
            raise ValueError(
                f'El archivo "{name}" no es una imagen PNG, JPG, WEBP o GIF valida.'
            )
        full_bytes, thumb_bytes = _optimize_image(image_bytes)
        saved_images.append(
            {
                "file_path": "",
                "original_name": name,
                "mime_type": "image/webp",
                "image_data_base64": base64.b64encode(full_bytes).decode("ascii"),
                "thumb_data_base64": base64.b64encode(thumb_bytes).decode("ascii"),
            }
        )
    return saved_images


def cleanup_saved_images(saved_images: Iterable[dict[str, str]]) -> None:
    for image in saved_images:
        _safe_unlink(str(image.get("file_path", "") or ""))


def backfill_image_thumbs(limit: int = 25) -> int:
    """Crea miniaturas para las fotos que se guardaron antes de existir la columna.

    Solo escribe en thumb_data_base64. Nunca borra ni modifica la foto original.
    """
    with get_connection() as connection:
        rows = connection.execute(
            text(
                """
                SELECT id, image_data_base64
                FROM recipe_images
                WHERE COALESCE(thumb_data_base64, '') = ''
                  AND COALESCE(image_data_base64, '') <> ''
                ORDER BY id ASC
                LIMIT :limit
                """
            ),
            {"limit": limit},
        ).fetchall()

    updated = 0
    for row in rows:
        image = row_to_dict(row)
        try:
            _, thumb = _optimize_image(base64.b64decode(image["image_data_base64"]))
        except Exception:  # noqa: BLE001
            continue
        with get_connection() as connection:
            connection.execute(
                text("UPDATE recipe_images SET thumb_data_base64 = :thumb WHERE id = :image_id"),
                {
                    "thumb": base64.b64encode(thumb).decode("ascii"),
                    "image_id": image["id"],
                },
            )
        updated += 1
    return updated


def set_favorite(recipe_id: int, favorite: bool) -> None:
    with get_connection() as connection:
        connection.execute(
            text("UPDATE recipes SET favorite = :favorite WHERE id = :recipe_id"),
            {
                "favorite": favorite if is_postgres() else int(favorite),
                "recipe_id": recipe_id,
            },
        )


def create_recipe(payload: RecipePayload, uploaded_files: Iterable | None = None) -> int:
    validate_payload(payload)
    image_rows = save_uploaded_images(uploaded_files or [])
    try:
        with get_connection() as connection:
            recipe_id = connection.execute(
                text(
                    """
                    INSERT INTO recipes (
                        name, description, category, prep_time_minutes,
                        servings, difficulty, notes, favorite, updated_at
                    )
                    VALUES (
                        :name, :description, :category, :prep_time_minutes,
                        :servings, :difficulty, :notes, :favorite, CURRENT_TIMESTAMP
                    )
                    RETURNING id
                    """
                ),
                {
                    "name": payload.name.strip(),
                    "description": payload.description.strip(),
                    "category": payload.category.strip(),
                    "prep_time_minutes": payload.prep_time_minutes,
                    "servings": payload.servings,
                    "difficulty": payload.difficulty.strip(),
                    "notes": payload.notes.strip(),
                    "favorite": payload.favorite if is_postgres() else int(payload.favorite),
                },
            ).scalar_one()

            connection.execute(
                text(
                    """
                    INSERT INTO recipe_ingredients (recipe_id, ingredient_name, ingredient_key, quantity)
                    VALUES (:recipe_id, :ingredient_name, :ingredient_key, :quantity)
                    """
                ),
                [
                    {
                        "recipe_id": recipe_id,
                        "ingredient_name": ingredient["ingredient_name"],
                        "ingredient_key": ingredient["ingredient_key"],
                        "quantity": ingredient["quantity"],
                    }
                    for ingredient in payload.ingredients
                ],
            )

            connection.execute(
                text(
                    """
                    INSERT INTO recipe_steps (recipe_id, step_number, instruction)
                    VALUES (:recipe_id, :step_number, :instruction)
                    """
                ),
                [
                    {
                        "recipe_id": recipe_id,
                        "step_number": step_number,
                        "instruction": instruction,
                    }
                    for step_number, instruction in enumerate(payload.steps, start=1)
                ],
            )

            if image_rows:
                connection.execute(
                    text(
                        """
                        INSERT INTO recipe_images (
                            recipe_id, file_path, original_name, mime_type,
                            image_data_base64, thumb_data_base64
                        )
                        VALUES (
                            :recipe_id, :file_path, :original_name, :mime_type,
                            :image_data_base64, :thumb_data_base64
                        )
                        """
                    ),
                    [
                        {
                            "recipe_id": recipe_id,
                            "file_path": image["file_path"],
                            "original_name": image["original_name"],
                            "mime_type": image["mime_type"],
                            "image_data_base64": image["image_data_base64"],
                            "thumb_data_base64": image["thumb_data_base64"],
                        }
                        for image in image_rows
                    ],
                )
    except exc.IntegrityError as error:
        cleanup_saved_images(image_rows)
        raise ValueError("Ya existe una receta con ese nombre. Usa otro nombre o edita la actual.") from error

    return int(recipe_id)


def update_recipe(
    recipe_id: int,
    payload: RecipePayload,
    uploaded_files: Iterable | None = None,
    replace_images: bool = False,
) -> None:
    validate_payload(payload)
    image_rows = save_uploaded_images(uploaded_files or [])
    try:
        with get_connection() as connection:
            connection.execute(
                text(
                    """
                    UPDATE recipes
                    SET name = :name,
                        description = :description,
                        category = :category,
                        prep_time_minutes = :prep_time_minutes,
                        servings = :servings,
                        difficulty = :difficulty,
                        notes = :notes,
                        favorite = :favorite,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :recipe_id
                    """
                ),
                {
                    "recipe_id": recipe_id,
                    "name": payload.name.strip(),
                    "description": payload.description.strip(),
                    "category": payload.category.strip(),
                    "prep_time_minutes": payload.prep_time_minutes,
                    "servings": payload.servings,
                    "difficulty": payload.difficulty.strip(),
                    "notes": payload.notes.strip(),
                    "favorite": payload.favorite if is_postgres() else int(payload.favorite),
                },
            )

            connection.execute(text("DELETE FROM recipe_ingredients WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})
            connection.execute(text("DELETE FROM recipe_steps WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})

            connection.execute(
                text(
                    """
                    INSERT INTO recipe_ingredients (recipe_id, ingredient_name, ingredient_key, quantity)
                    VALUES (:recipe_id, :ingredient_name, :ingredient_key, :quantity)
                    """
                ),
                [
                    {
                        "recipe_id": recipe_id,
                        "ingredient_name": ingredient["ingredient_name"],
                        "ingredient_key": ingredient["ingredient_key"],
                        "quantity": ingredient["quantity"],
                    }
                    for ingredient in payload.ingredients
                ],
            )
            connection.execute(
                text(
                    """
                    INSERT INTO recipe_steps (recipe_id, step_number, instruction)
                    VALUES (:recipe_id, :step_number, :instruction)
                    """
                ),
                [
                    {
                        "recipe_id": recipe_id,
                        "step_number": step_number,
                        "instruction": instruction,
                    }
                    for step_number, instruction in enumerate(payload.steps, start=1)
                ],
            )

            if replace_images:
                old_images = rows_to_dicts(
                    connection.execute(
                        text("SELECT file_path FROM recipe_images WHERE recipe_id = :recipe_id"),
                        {"recipe_id": recipe_id},
                    ).fetchall()
                )
                connection.execute(text("DELETE FROM recipe_images WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})
                for image in old_images:
                    _safe_unlink(str(image.get("file_path", "") or ""))

            if image_rows:
                connection.execute(
                    text(
                        """
                        INSERT INTO recipe_images (
                            recipe_id, file_path, original_name, mime_type,
                            image_data_base64, thumb_data_base64
                        )
                        VALUES (
                            :recipe_id, :file_path, :original_name, :mime_type,
                            :image_data_base64, :thumb_data_base64
                        )
                        """
                    ),
                    [
                        {
                            "recipe_id": recipe_id,
                            "file_path": image["file_path"],
                            "original_name": image["original_name"],
                            "mime_type": image["mime_type"],
                            "image_data_base64": image["image_data_base64"],
                            "thumb_data_base64": image["thumb_data_base64"],
                        }
                        for image in image_rows
                    ],
                )
    except exc.IntegrityError as error:
        cleanup_saved_images(image_rows)
        raise ValueError("Ya existe otra receta con ese nombre. Elige un nombre distinto.") from error


def delete_recipe(recipe_id: int) -> None:
    with get_connection() as connection:
        image_rows = rows_to_dicts(
            connection.execute(
                text("SELECT file_path FROM recipe_images WHERE recipe_id = :recipe_id"),
                {"recipe_id": recipe_id},
            ).fetchall()
        )
        # Borrado explicito de los hijos: no depende de que la base tenga
        # activado ON DELETE CASCADE (SQLite lo ignora por defecto).
        connection.execute(text("DELETE FROM recipe_images WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})
        connection.execute(text("DELETE FROM recipe_ingredients WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})
        connection.execute(text("DELETE FROM recipe_steps WHERE recipe_id = :recipe_id"), {"recipe_id": recipe_id})
        connection.execute(text("DELETE FROM recipes WHERE id = :recipe_id"), {"recipe_id": recipe_id})

    for image in image_rows:
        _safe_unlink(str(image.get("file_path", "") or ""))


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_recipes(search_term: str = "", category: str = "") -> list[dict]:
    filters = []
    params: dict[str, str] = {}

    if search_term.strip():
        filters.append(
            "(LOWER(r.name) LIKE :wildcard ESCAPE '\\' "
            "OR LOWER(COALESCE(ri.ingredient_name, '')) LIKE :wildcard ESCAPE '\\')"
        )
        params["wildcard"] = f"%{_like_escape(search_term.strip().lower())}%"

    if category.strip() and category.strip() != "Todas":
        filters.append("r.category = :category")
        params["category"] = category.strip()

    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
    with get_connection() as connection:
        rows = connection.execute(
            text(
                f"""
                SELECT DISTINCT
                    r.id,
                    r.name,
                    r.description,
                    r.category,
                    r.prep_time_minutes,
                    r.servings,
                    r.difficulty,
                    r.notes,
                    r.favorite,
                    r.created_at,
                    r.updated_at
                FROM recipes r
                LEFT JOIN recipe_ingredients ri ON ri.recipe_id = r.id
                {where_clause}
                ORDER BY r.favorite DESC, r.updated_at DESC, r.name ASC
                """
            ),
            params,
        ).fetchall()
    return rows_to_dicts(rows)


def list_recipes_with_details(search_term: str = "", category: str = "") -> list[dict]:
    """Recetas con ingredientes, pasos e imagen principal en 5 consultas fijas.

    Evita el patron N+1 (una consulta extra por receta) que hacia lenta la app
    y multiplicaba el trafico a la base de datos en la nube.
    """
    summaries = list_recipes(search_term, category)
    if not summaries:
        return []

    recipe_ids = [int(recipe["id"]) for recipe in summaries]
    id_params = {"recipe_ids": recipe_ids}

    with get_connection() as connection:
        ingredient_rows = connection.execute(
            text(
                """
                SELECT recipe_id, ingredient_name, ingredient_key, quantity
                FROM recipe_ingredients
                WHERE recipe_id IN :recipe_ids
                ORDER BY ingredient_name ASC
                """
            ).bindparams(bindparam("recipe_ids", expanding=True)),
            id_params,
        ).fetchall()
        step_rows = connection.execute(
            text(
                """
                SELECT recipe_id, step_number, instruction
                FROM recipe_steps
                WHERE recipe_id IN :recipe_ids
                ORDER BY step_number ASC
                """
            ).bindparams(bindparam("recipe_ids", expanding=True)),
            id_params,
        ).fetchall()
        image_rows = connection.execute(
            text(
                """
                SELECT id, recipe_id, file_path, original_name, mime_type
                FROM recipe_images
                WHERE recipe_id IN :recipe_ids
                ORDER BY id ASC
                """
            ).bindparams(bindparam("recipe_ids", expanding=True)),
            id_params,
        ).fetchall()

        first_image_by_recipe: dict[int, dict] = {}
        for row in image_rows:
            image = row_to_dict(row)
            first_image_by_recipe.setdefault(int(image["recipe_id"]), image)

        image_data: dict[int, str] = {}
        first_image_ids = [int(image["id"]) for image in first_image_by_recipe.values()]
        if first_image_ids:
            for row in connection.execute(
                text(
                    """
                    SELECT id,
                           CASE WHEN COALESCE(thumb_data_base64, '') <> ''
                                THEN thumb_data_base64
                                ELSE COALESCE(image_data_base64, '')
                           END AS preview_data
                    FROM recipe_images
                    WHERE id IN :image_ids
                    """
                ).bindparams(bindparam("image_ids", expanding=True)),
                {"image_ids": first_image_ids},
            ):
                data = row_to_dict(row)
                image_data[int(data["id"])] = data["preview_data"] or ""

    ingredients_by_recipe: dict[int, list[dict]] = {}
    for row in ingredient_rows:
        item = row_to_dict(row)
        ingredients_by_recipe.setdefault(int(item["recipe_id"]), []).append(
            {
                "ingredient_name": item["ingredient_name"],
                "ingredient_key": item["ingredient_key"],
                "quantity": item["quantity"],
            }
        )

    steps_by_recipe: dict[int, list[dict]] = {}
    for row in step_rows:
        item = row_to_dict(row)
        steps_by_recipe.setdefault(int(item["recipe_id"]), []).append(
            {"step_number": item["step_number"], "instruction": item["instruction"]}
        )

    detailed_recipes: list[dict] = []
    for summary in summaries:
        recipe_id = int(summary["id"])
        recipe = dict(summary)
        recipe["ingredients"] = ingredients_by_recipe.get(recipe_id, [])
        recipe["steps"] = steps_by_recipe.get(recipe_id, [])
        first_image = first_image_by_recipe.get(recipe_id)
        if first_image:
            recipe["images"] = [
                {
                    "id": first_image["id"],
                    "file_path": first_image["file_path"],
                    "original_name": first_image["original_name"],
                    "mime_type": first_image["mime_type"],
                    "image_data_base64": image_data.get(int(first_image["id"]), ""),
                }
            ]
        else:
            recipe["images"] = []
        detailed_recipes.append(recipe)
    return detailed_recipes


def get_recipe(recipe_id: int) -> dict | None:
    with get_connection() as connection:
        recipe_row = connection.execute(
            text(
                """
                SELECT id, name, description, category, prep_time_minutes, servings,
                       difficulty, notes, favorite, created_at, updated_at
                FROM recipes
                WHERE id = :recipe_id
                """
            ),
            {"recipe_id": recipe_id},
        ).fetchone()
        if recipe_row is None:
            return None

        ingredients = connection.execute(
            text(
                """
                SELECT ingredient_name, ingredient_key, quantity
                FROM recipe_ingredients
                WHERE recipe_id = :recipe_id
                ORDER BY ingredient_name ASC
                """
            ),
            {"recipe_id": recipe_id},
        ).fetchall()
        steps = connection.execute(
            text(
                """
                SELECT step_number, instruction
                FROM recipe_steps
                WHERE recipe_id = :recipe_id
                ORDER BY step_number ASC
                """
            ),
            {"recipe_id": recipe_id},
        ).fetchall()
        images = connection.execute(
            text(
                """
                SELECT id, file_path, original_name, mime_type,
                       image_data_base64, thumb_data_base64
                FROM recipe_images
                WHERE recipe_id = :recipe_id
                ORDER BY id ASC
                """
            ),
            {"recipe_id": recipe_id},
        ).fetchall()

    recipe_dict = row_to_dict(recipe_row)
    recipe_dict["ingredients"] = rows_to_dicts(ingredients)
    recipe_dict["steps"] = rows_to_dicts(steps)
    recipe_dict["images"] = rows_to_dicts(images)
    return recipe_dict


def get_categories() -> list[str]:
    with get_connection() as connection:
        rows = connection.execute(
            text(
                """
                SELECT DISTINCT category
                FROM recipes
                WHERE TRIM(category) <> ''
                ORDER BY category ASC
                """
            )
        ).fetchall()
    return [row_to_dict(row)["category"] for row in rows]


def get_all_known_ingredients() -> list[str]:
    with get_connection() as connection:
        rows = connection.execute(
            text(
                """
                SELECT DISTINCT ingredient_name
                FROM recipe_ingredients
                ORDER BY ingredient_name ASC
                """
            )
        ).fetchall()
    return [row_to_dict(row)["ingredient_name"] for row in rows]


def get_dashboard_stats() -> dict[str, int]:
    with get_connection() as connection:
        recipes_count = connection.execute(text("SELECT COUNT(*) AS total FROM recipes")).scalar_one()
        ingredients_count = connection.execute(
            text("SELECT COUNT(DISTINCT ingredient_key) AS total FROM recipe_ingredients")
        ).scalar_one()
        favorites_count = connection.execute(
            text("SELECT COUNT(*) AS total FROM recipes WHERE favorite = :favorite"),
            {"favorite": True if is_postgres() else 1},
        ).scalar_one()
    return {
        "recipes": int(recipes_count),
        "ingredients": int(ingredients_count),
        "favorites": int(favorites_count),
    }


def build_backup_zip() -> bytes:
    """Empaqueta todas las recetas y sus fotos en un ZIP descargable."""
    import json
    import re
    import zipfile

    buffer = io.BytesIO()
    payload: dict = {"version": 1, "recetas": []}
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for summary in list_recipes():
            recipe = get_recipe(int(summary["id"]))
            if not recipe:
                continue
            image_files = []
            for index, image in enumerate(recipe["images"], start=1):
                raw = image.get("image_data_base64") or ""
                if not raw:
                    continue
                try:
                    image_bytes = base64.b64decode(raw)
                except Exception:  # noqa: BLE001
                    continue
                safe_name = re.sub(
                    r"[^A-Za-z0-9._-]+",
                    "_",
                    str(image.get("original_name") or f"foto{index}.webp"),
                )
                member = f"fotos/{recipe['id']}_{index}_{safe_name}"
                archive.writestr(member, image_bytes)
                image_files.append(member)
            stored = dict(recipe)
            stored.pop("images", None)
            stored["archivos_de_fotos"] = image_files
            payload["recetas"].append(stored)
        archive.writestr(
            "recetas.json",
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        )
    return buffer.getvalue()


def get_pantry_suggestions(pantry_items: Iterable[str], recipes: list[dict] | None = None) -> list[dict]:
    pantry_keys = {normalize_text(item) for item in pantry_items if normalize_text(item)}
    suggestions: list[dict] = []

    full_recipes = recipes if recipes is not None else list_recipes_with_details()
    for full_recipe in full_recipes:
        ingredient_keys = {ingredient["ingredient_key"] for ingredient in full_recipe["ingredients"]}
        total = len(ingredient_keys)
        matched = len(ingredient_keys & pantry_keys)
        missing = [
            ingredient["ingredient_name"]
            for ingredient in full_recipe["ingredients"]
            if ingredient["ingredient_key"] not in pantry_keys
        ]
        suggestions.append(
            {
                "recipe": full_recipe,
                "total_ingredients": total,
                "matched_ingredients": matched,
                "missing_ingredients": missing,
                "can_make_now": len(missing) == 0 and total > 0,
                "match_percentage": round((matched / total) * 100) if total else 0,
            }
        )

    suggestions = [item for item in suggestions if item["matched_ingredients"] > 0]
    suggestions.sort(
        key=lambda item: (
            not item["can_make_now"],
            len(item["missing_ingredients"]),
            -item["matched_ingredients"],
            item["recipe"]["name"].lower(),
        )
    )
    return suggestions

