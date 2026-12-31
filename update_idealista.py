import os
import sys
import json
import time
import base64
import argparse
from datetime import datetime

import requests
import pandas as pd
import geopandas as gpd
from shapely.geometry import Point


class IdealistaQuotaError(Exception):
    """Excepción lanzada cuando se supera la cuota de la API o rate limit persistente."""
    pass


# ==== CREDENCIALES IDEALISTA ====
CLIENT_ID = os.getenv("CLIENT_ID")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")

# ==== CREDENCIALES TELEGRAM ====
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# ==== PARÁMETROS GENERALES Y SEGURIDAD ====
BASE_URL = 'https://api.idealista.com/3.5/'
COUNTRY = 'es'
LANGUAGE = 'es'
MAX_ITEMS = '50'
PROPERTY_TYPE = 'homes'
ORDER = 'priceDown'
SORT = 'desc'
REQUEST_DELAY = 1.2        # Pausa en segundos entre peticiones para respetar rate limit (1 req/s)
REQUEST_TIMEOUT = 25       # Timeout en segundos por petición HTTP
DEFAULT_MAX_PAGES = 5      # Límite por defecto de páginas por consulta para proteger cuota mensual
SINCE_LAST_TWO_DAYS = "Y"  # Idealista API: last two days for sale listings

# ==== CONFIGURACIÓN DE UBICACIONES ====
LOCATIONS = {
    "vall": {
        "name": "La Vall d'Uixó (5km radio)",
        "center": "39.825749,-0.232300",
        "distance": "5000",
        "csv_path": "historial_idealista.csv",
        "geojson_path": "Lavall_wgs84.geojson",
    },
    "cordoba": {
        "name": "Córdoba (5km radio)",
        "center": "37.892375,-4.780324",
        "distance": "5000",
        "csv_path": "historial_idealista_cordoba.csv",
        "geojson_path": None,
        "operations": ("sale",),
        "since_date": SINCE_LAST_TWO_DAYS,
        "order": "publicationDate",
        "sort": SORT,
        "max_pages": DEFAULT_MAX_PAGES,
        "unique_properties": True,
    },
}


def get_access_token(session: requests.Session | None = None) -> str:
    credentials = f"{CLIENT_ID}:{CLIENT_SECRET}"
    encoded_credentials = base64.b64encode(credentials.encode()).decode()

    token_url = "https://api.idealista.com/oauth/token"
    data = {"grant_type": "client_credentials", "scope": "read"}
    headers = {
        "Authorization": f"Basic {encoded_credentials}",
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"
    }

    http_client = session if session is not None else requests
    response = http_client.post(token_url, data=data, headers=headers, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()["access_token"]


def define_search_url(
    operation: str,
    page: int,
    center: str,
    distance: str,
    since_date: str | None = None,
    order: str = ORDER,
    sort: str = SORT,
) -> str:
    url = (
        BASE_URL
        + COUNTRY
        + '/search?operation=' + operation
        + '&maxItems=' + MAX_ITEMS
        + '&order=' + order
        + '&center=' + center
        + '&distance=' + distance
        + '&propertyType=' + PROPERTY_TYPE
        + '&sort=' + sort
        + f'&numPage={page}'
        + '&language=' + LANGUAGE
    )
    if since_date is not None:
        url += '&sinceDate=' + since_date
    return url


def search_api(url: str, token: str, session: requests.Session | None = None, max_retries: int = 3) -> dict:
    headers = {'Content-Type': "application/json", 'Authorization': 'Bearer ' + token}
    http_client = session if session is not None else requests

    for attempt in range(max_retries):
        try:
            response = http_client.post(url, headers=headers, timeout=REQUEST_TIMEOUT)
            
            if response.status_code == 429:
                wait_time = (attempt + 1) * 5
                try:
                    error_data = response.json()
                    error_msg = error_data.get("message", response.text[:200])
                except Exception:
                    error_msg = response.text[:200]

                print(f"   ⏳ Rate limit / Cuota detectado (HTTP 429: {error_msg}). Pausa de {wait_time}s ({attempt + 1}/{max_retries})...")
                
                if attempt < max_retries - 1:
                    time.sleep(wait_time)
                    continue
                else:
                    raise IdealistaQuotaError(f"HTTP 429 - Cuota mensual agotada o exceso de peticiones: {error_msg}")

            if 400 <= response.status_code < 500:
                error_body = response.text[:300]
                print(f"   ❌ Error cliente HTTP {response.status_code}: {error_body}")
                raise requests.exceptions.HTTPError(
                    f"HTTP {response.status_code}: {error_body}",
                    response=response,
                )

            response.raise_for_status()
            return json.loads(response.text)
        except IdealistaQuotaError:
            raise
        except requests.exceptions.HTTPError as http_err:
            if http_err.response is not None and 400 <= http_err.response.status_code < 500:
                raise
            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 3
                print(f"   ⚠️ Error HTTP ({http_err}). Reintentando en {wait_time}s ({attempt + 1}/{max_retries})...")
                time.sleep(wait_time)
            else:
                raise http_err
        except requests.exceptions.RequestException as req_err:
            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 3
                print(f"   ⚠️ Error de red ({req_err}). Reintentando en {wait_time}s ({attempt + 1}/{max_retries})...")
                time.sleep(wait_time)
            else:
                raise req_err

    response.raise_for_status()
    return json.loads(response.text)


def results_to_df(results: dict, operation: str) -> pd.DataFrame:
    df = pd.DataFrame.from_dict(results.get('elementList', []))
    if df.empty:
        return df
    df['operation'] = operation
    df['updateDate'] = datetime.now().strftime("%Y-%m-%d")
    return df


def get_all_results(
    operation: str,
    token: str,
    center: str,
    distance: str,
    session: requests.Session | None = None,
    max_pages: int | None = DEFAULT_MAX_PAGES,
    since_date: str | None = None,
    order: str = ORDER,
    sort: str = SORT,
) -> pd.DataFrame:
    page = 1
    all_dfs = []
    visited_pages = set()

    while True:
        # Salvaguarda 1: Límite duro contra bucles infinitos y protección de cuota
        if max_pages is not None and page > max_pages:
            print(f"   🛑 Límite de seguridad alcanzado ({max_pages} páginas) para '{operation}'. Deteniendo paginación.")
            break

        # Salvaguarda 2: Detección de ciclos de páginas repetidas
        if page in visited_pages:
            print(f"   🛑 Detección de ciclo de página repetida (pág. {page}). Deteniendo paginación.")
            break
        visited_pages.add(page)

        url = define_search_url(
            operation,
            page,
            center,
            distance,
            since_date=since_date,
            order=order,
            sort=sort,
        )
        try:
            results = search_api(url, token, session=session)
        except IdealistaQuotaError:
            # Si se agotó la cuota, relanzar para detener todo el proceso inmediatamente
            raise
        except Exception as e:
            print(f"   ⚠️ Detenida la descarga en la página {page} para '{operation}' ({e}). Conservando datos descargados.")
            break

        if 'elementList' not in results or not results['elementList']:
            total_items = results.get('total', 0)
            print(f"   • [{operation}] página {page}: sin resultados (total API: {total_items})")
            break

        df = results_to_df(results, operation)
        if not df.empty:
            all_dfs.append(df)

        try:
            total_pages = int(results.get('totalPages', 1))
            actual_page = int(results.get('actualPage', page))
        except (ValueError, TypeError):
            total_pages = 1
            actual_page = page

        total_items = results.get('total', '?')
        print(f"   • [{operation}] página {actual_page}/{total_pages} (total API: {total_items}, obtenidos en página: {len(df)})")

        if actual_page >= total_pages:
            break

        page += 1
        time.sleep(REQUEST_DELAY)

    if not all_dfs:
        return pd.DataFrame()

    return pd.concat(all_dfs, ignore_index=True)


def _normalize_property_code(value) -> str | None:
    if pd.isna(value):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    code = str(value).strip()
    return code if code else None


def _dedupe_unique_property_codes(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    if "propertyCode" not in df.columns:
        raise KeyError("Los datos del CSV no contienen la columna 'propertyCode'")
    norm_codes = df["propertyCode"].map(_normalize_property_code)
    has_code = norm_codes.notna()
    coded_mask = ~norm_codes[has_code].duplicated(keep="first")
    keep_indices = coded_mask[coded_mask].index.union(df.index[~has_code])
    return df.loc[df.index.isin(keep_indices)].copy()


def _filter_new_unique_properties(existing_df: pd.DataFrame, new_df: pd.DataFrame) -> pd.DataFrame:
    if new_df.empty:
        return new_df
    if "propertyCode" not in new_df.columns:
        raise KeyError("Los datos nuevos no contienen la columna 'propertyCode'")

    deduped_new = _dedupe_unique_property_codes(new_df)
    if existing_df.empty:
        return deduped_new
    if "propertyCode" not in existing_df.columns:
        raise KeyError("Los datos del CSV no contienen la columna 'propertyCode'")

    existing_codes = {
        code for code in existing_df["propertyCode"].map(_normalize_property_code)
        if code is not None
    }
    new_codes = deduped_new["propertyCode"].map(_normalize_property_code)
    is_new = new_codes.isna() | ~new_codes.isin(existing_codes)
    return deduped_new.loc[is_new].copy()


def update_csv(
    csv_path: str,
    new_data: pd.DataFrame,
    operation_filter: str | None = None,
    unique_properties: bool = False
) -> pd.DataFrame:
    file_exists = os.path.exists(csv_path)
    if new_data.empty and operation_filter is None:
        if file_exists:
            return pd.read_csv(csv_path, header=0, encoding='utf-8', low_memory=False)
        return pd.DataFrame()

    old_data = pd.read_csv(csv_path, header=0, encoding='utf-8', low_memory=False) if file_exists else pd.DataFrame()

    if unique_properties:
        old_filtered = old_data
        new_filtered = new_data
        if operation_filter is not None:
            if not old_filtered.empty:
                if "operation" not in old_filtered.columns:
                    raise KeyError("Los datos del CSV no contienen la columna 'operation'")
                old_filtered = old_filtered[old_filtered["operation"] == operation_filter]
            if not new_filtered.empty:
                if "operation" not in new_filtered.columns:
                    raise KeyError("Los datos nuevos no contienen la columna 'operation'")
                new_filtered = new_filtered[new_filtered["operation"] == operation_filter]

        old_deduped = _dedupe_unique_property_codes(old_filtered)
        new_only = _filter_new_unique_properties(old_deduped, new_filtered)

        if old_deduped.empty and new_only.empty:
            if file_exists and len(old_data) > 0:
                old_deduped.to_csv(csv_path, index=False, encoding='utf-8')
            return old_deduped

        changed = (not file_exists) or (len(old_deduped) != len(old_data)) or (not new_only.empty)
        if not changed:
            return old_deduped

        combined = pd.concat([old_deduped, new_only], ignore_index=True) if not old_deduped.empty else new_only
        combined.to_csv(csv_path, index=False, encoding='utf-8')
        return combined

    combined = pd.concat([old_data, new_data], ignore_index=True) if file_exists else new_data

    if operation_filter is not None and not combined.empty:
        if "operation" not in combined.columns:
            raise KeyError("Los datos del CSV no contienen la columna 'operation'")
        combined = combined[combined["operation"] == operation_filter]

    if not combined.empty:
        combined.drop_duplicates(subset=["propertyCode", "updateDate"], inplace=True)

    if combined.empty and not file_exists:
        return combined

    combined.to_csv(csv_path, index=False, encoding='utf-8')
    return combined


def send_telegram_message(message: str) -> bool:
    if not TELEGRAM_BOT_TOKEN:
        return False
    if not TELEGRAM_CHAT_ID:
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
        response = requests.post(url, data=data, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        ok = bool(response.json().get("ok"))
        return ok
    except Exception as e:
        print(f"❌ Error al enviar mensaje a Telegram: {e}")
        return False


def create_summary_message(location_name: str, csv_path: str, df_total: pd.DataFrame, df_final: pd.DataFrame) -> str:
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_new = len(df_total) if df_total is not None else 0
    total_accumulated = len(df_final) if df_final is not None else 0
    rent_count = len(df_total[df_total['operation'] == 'rent']) if (df_total is not None and 'operation' in df_total.columns) else 0
    sale_count = len(df_total[df_total['operation'] == 'sale']) if (df_total is not None and 'operation' in df_total.columns) else 0

    try:
        if df_total is not None and 'price' in df_total.columns:
            avg_price_rent = df_total[df_total['operation'] == 'rent']['price'].mean() if rent_count > 0 else 0
            avg_price_sale = df_total[df_total['operation'] == 'sale']['price'].mean() if sale_count > 0 else 0
            price_info = f"\n💰 <b>Precios promedio:</b>\n   • Alquiler: {avg_price_rent:.0f}€\n   • Venta: {avg_price_sale:.0f}€"
        else:
            price_info = ""
    except Exception:
        price_info = ""

    message = f"""
🏠 <b>Actualización Idealista Completada</b>
⏰ <b>Fecha:</b> {current_time}
📍 <b>Ubicación:</b> {location_name}

📊 <b>Resumen de resultados:</b>
   • Nuevas propiedades: {total_new}
   • Alquiler: {rent_count}
   • Venta: {sale_count}
   • Total acumulado: {total_accumulated}{price_info}

✅ <b>Estado:</b> Archivo CSV actualizado correctamente
📁 <b>Ruta:</b> {csv_path}
"""
    return message.strip()


def assign_cusec_to_csv(csv_path: str, geojson_path: str | None) -> pd.DataFrame:
    if not geojson_path or not os.path.exists(geojson_path):
        return pd.read_csv(csv_path, low_memory=False) if os.path.exists(csv_path) else pd.DataFrame()

    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"No existe {csv_path}")
    df = pd.read_csv(csv_path, low_memory=False)
    if 'CUSEC' not in df.columns:
        df['CUSEC'] = None
    df['CUSEC'] = df['CUSEC'].astype(object)

    mask_missing = df['CUSEC'].isna() | (df['CUSEC'] == '')
    df_missing = df.loc[mask_missing].copy()
    if df_missing.empty:
        return df

    if not {'latitude', 'longitude'}.issubset(df_missing.columns):
        return df

    df_missing = df_missing.dropna(subset=['latitude', 'longitude']).copy()
    if df_missing.empty:
        return df

    df_missing['geometry'] = df_missing.apply(lambda r: Point(r['longitude'], r['latitude']), axis=1)
    gdf_props = gpd.GeoDataFrame(df_missing, geometry='geometry', crs="EPSG:4326")

    gdf_dist = gpd.read_file(geojson_path)
    if 'CUSEC' not in gdf_dist.columns:
        raise KeyError("La capa de distritos no contiene columna 'CUSEC'")
    gdf_dist = gdf_dist[['CUSEC', 'geometry']].copy()
    if gdf_dist.crs != gdf_props.crs:
        gdf_dist = gdf_dist.to_crs(gdf_props.crs)
    try:
        gdf_dist['geometry'] = gdf_dist['geometry'].buffer(0)
    except Exception:
        pass

    gdf_join = gpd.sjoin(gdf_props, gdf_dist, how='left', predicate='intersects', lsuffix='__prop', rsuffix='__dist')
    cusec_cols = [c for c in gdf_join.columns if c.startswith('CUSEC')]
    cusec_dist_col = next((c for c in cusec_cols if c.endswith('__dist')), ('CUSEC' if 'CUSEC' in gdf_join.columns else (cusec_cols[0] if cusec_cols else None)))

    if (cusec_dist_col is None) or gdf_join[cusec_dist_col].isna().all():
        gdf_join = gpd.sjoin(gdf_props, gdf_dist, how='left', predicate='within', lsuffix='__prop', rsuffix='__dist')
        cusec_cols = [c for c in gdf_join.columns if c.startswith('CUSEC')]
        cusec_dist_col = next((c for c in cusec_cols if c.endswith('__dist')), ('CUSEC' if 'CUSEC' in gdf_join.columns else (cusec_cols[0] if cusec_cols else None)))

    if cusec_dist_col and (cusec_dist_col in gdf_join.columns):
        cusec_by_code = gdf_join.set_index('propertyCode')[cusec_dist_col].astype(str).to_dict()
        before = df['CUSEC'].notna().sum()
        df.loc[mask_missing, 'CUSEC'] = df.loc[mask_missing, 'propertyCode'].map(cusec_by_code).fillna(df.loc[mask_missing, 'CUSEC'])
        after = df['CUSEC'].notna().sum()
        assigned = after - before
        df.to_csv(csv_path, index=False, encoding='utf-8')
    else:
        print("❌ No se pudo identificar la columna de CUSEC tras el join.")

    return df


def process_location(
    location: dict,
    token: str,
    session: requests.Session | None = None,
    max_pages: int | None = None
) -> None:
    name = location["name"]
    center = location["center"]
    distance = location["distance"]
    csv_path = location["csv_path"]
    geojson_path = location.get("geojson_path")

    print(f"\n📍 Procesando ubicación: {name} (Centro: {center}, Radio: {int(distance)//1000}km)...")

    operations = location.get("operations", ("rent", "sale"))
    location_max_pages = max_pages if max_pages is not None else location.get("max_pages", DEFAULT_MAX_PAGES)
    since_date = location.get("since_date")
    order = location.get("order", ORDER)
    sort = location.get("sort", SORT)
    unique_properties = location.get("unique_properties", False)
    result_frames = []
    for operation in operations:
        df_operation = get_all_results(
            operation,
            token,
            center,
            distance,
            session=session,
            max_pages=location_max_pages,
            since_date=since_date,
            order=order,
            sort=sort,
        )
        print(f"   • {'Alquiler' if operation == 'rent' else 'Venta'}: {len(df_operation)} propiedades obtenidas")
        result_frames.append(df_operation)

    df_total = pd.concat(result_frames, ignore_index=True) if result_frames else pd.DataFrame()
    operation_filter = operations[0] if len(operations) == 1 else None

    df_summary_new = df_total
    if unique_properties:
        existing_df = (
            pd.read_csv(csv_path, header=0, encoding='utf-8', low_memory=False)
            if os.path.exists(csv_path)
            else pd.DataFrame()
        )
        if operation_filter is not None and not existing_df.empty and "operation" in existing_df.columns:
            existing_df = existing_df[existing_df["operation"] == operation_filter]
        df_candidate = df_total
        if operation_filter is not None and not df_candidate.empty and "operation" in df_candidate.columns:
            df_candidate = df_candidate[df_candidate["operation"] == operation_filter]
        df_summary_new = _filter_new_unique_properties(existing_df, df_candidate)
        skipped = len(df_candidate) - len(df_summary_new)
        print(f"   • Nuevas propiedades únicas: {len(df_summary_new)} (descartadas por duplicado/existente: {skipped})")

    df_final = update_csv(
        csv_path,
        df_total,
        operation_filter=operation_filter,
        unique_properties=unique_properties
    )
    print(f"   • CSV actualizado en '{csv_path}' con {len(df_final)} filas acumuladas.")

    if geojson_path and not df_total.empty:
        df_final = assign_cusec_to_csv(csv_path, geojson_path)

    summary_message = create_summary_message(name, csv_path, df_summary_new, df_final)
    send_telegram_message(summary_message)


def parse_args():
    default_loc = os.getenv("LOCATION", "all").lower()
    parser = argparse.ArgumentParser(description="Actualizador de Idealista multi-ubicación con protecciones anti-bucle y control de cuota.")
    parser.add_argument(
        "--location", "-l",
        choices=list(LOCATIONS.keys()) + ["all"],
        default=default_loc if default_loc in list(LOCATIONS.keys()) + ["all"] else "all",
        help="Ubicación a procesar: 'vall', 'cordoba' o 'all' (por defecto: all o variable de entorno LOCATION)."
    )
    parser.add_argument(
        "--max-pages", "-m",
        type=int,
        default=None,
        help=f"Límite máximo de páginas por operación (por defecto: según ubicación; {DEFAULT_MAX_PAGES} para las ubicaciones sin límite propio)."
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    target_locations = LOCATIONS.values() if args.location == "all" else [LOCATIONS[args.location]]

    page_limit = args.max_pages if args.max_pages is not None else "según ubicación"
    print(f"🚀 Iniciando actualización de Idealista (Ubicación: '{args.location}', Límite máx. páginas: {page_limit})...")
    session = requests.Session()
    try:
        token = get_access_token(session=session)

        for loc in target_locations:
            try:
                process_location(loc, token, session=session, max_pages=args.max_pages)
            except IdealistaQuotaError as q_err:
                error_message = f"🚨 <b>Cuota de API Idealista agotada (HTTP 429):</b>\n\n{str(q_err)}"
                print(f"\n❌ Deteniendo ejecución por cuota de API agotada: {q_err}")
                try:
                    send_telegram_message(error_message)
                except Exception:
                    pass
                sys.exit(1)
            except Exception as loc_error:
                error_message = f"❌ <b>Error al procesar {loc['name']}:</b>\n\n{str(loc_error)}"
                print(f"Error en {loc['name']}: {loc_error}")
                try:
                    send_telegram_message(error_message)
                except Exception:
                    pass

    except IdealistaQuotaError as q_err:
        error_message = f"🚨 <b>Cuota de API Idealista agotada (HTTP 429):</b>\n\n{str(q_err)}"
        print(f"\n❌ Error de cuota: {q_err}")
        try:
            send_telegram_message(error_message)
        except Exception:
            pass
        sys.exit(1)
    except Exception as e:
        error_message = f"❌ <b>Error general en la actualización de Idealista:</b>\n\n{str(e)}"
        print(f"Error general: {e}")
        try:
            send_telegram_message(error_message)
        except Exception:
            pass
        sys.exit(1)
    finally:
        session.close()
