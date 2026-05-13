import io
import mimetypes
import re
import time
import unicodedata
import zipfile
from collections import defaultdict
from pathlib import Path

import pandas as pd
import requests
import streamlit as st


# =========================================================
# NailVesta Shopify Product Image Uploader
# =========================================================

st.set_page_config(
    page_title="NailVesta Shopify Product Image Uploader",
    page_icon="💅",
    layout="wide",
)

st.title("💅 NailVesta Shopify Product Image Uploader")
st.caption(
    "Upload ZIP images named like `Acai Bloom_5065.JPG`, match them to Shopify products, "
    "and add 2 images to each matched product."
)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


# =========================================================
# Basic helpers
# =========================================================

def get_secret(name: str, default: str = "") -> str:
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


def require_app_password():
    """
    Simple password gate for public deployment.
    Set APP_PASSWORD in Streamlit Cloud Secrets.
    If APP_PASSWORD is not set, local development continues without login.
    """
    app_password = str(get_secret("APP_PASSWORD", "")).strip()

    if not app_password:
        st.sidebar.warning("APP_PASSWORD is not set. Local/no-login mode is active.")
        return

    if st.session_state.get("app_authenticated") is True:
        return

    st.title("💅 NailVesta Shopify Product Image Uploader")
    st.info("请输入内部访问密码后再使用这个工具。")

    typed_password = st.text_input("Access password", type="password")

    if st.button("Log in"):
        if typed_password == app_password:
            st.session_state["app_authenticated"] = True
            st.rerun()
        else:
            st.error("Password is incorrect.")

    st.stop()


require_app_password()


def normalize_shop_domain(value: str) -> str:
    """
    Accepts:
      wkb1va-ze
      wkb1va-ze.myshopify.com
      https://wkb1va-ze.myshopify.com/admin

    Do not use your storefront custom domain, e.g. nailvesta.com.
    Shopify Admin API token endpoint expects the myshopify domain.
    """
    value = str(value or "").strip()
    value = value.replace("https://", "").replace("http://", "")
    value = value.replace("/admin", "")
    value = value.strip().strip("/")

    if not value:
        return ""

    if value.endswith(".myshopify.com"):
        return value

    if "." not in value:
        return f"{value}.myshopify.com"

    return value


def validate_shop_domain(shop: str):
    shop = normalize_shop_domain(shop)
    if not shop:
        raise RuntimeError("Please enter your Shopify myshopify domain or store handle.")
    if not shop.endswith(".myshopify.com"):
        raise RuntimeError(
            "Please use your `.myshopify.com` domain, not the storefront custom domain. "
            "Example: `wkb1va-ze.myshopify.com` or just `wkb1va-ze`."
        )
    return shop


def slugify(text: str) -> str:
    """
    Convert product title / filename base to Shopify-like handle.
    Example:
      Acai Bloom -> acai-bloom
      Tropic Shell -> tropic-shell
    """
    text = str(text or "").strip()
    text = text.replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text)
    text = text.strip("-")
    return text


def parse_image_key_and_order(file_path: str):
    """
    Supported filename formats:

    1) Product English Name + numeric photo code:
       Acai Bloom_5065.JPG      -> key=acai-bloom, order=5065
       Acai Bloom_5066.JPG      -> key=acai-bloom, order=5066
       Apricot Cream_5202.JPG   -> key=apricot-cream, order=5202

    2) Product handle/name + __1 / __2:
       tropic-shell__1.jpg      -> key=tropic-shell, order=1
       Tropic Shell__2.jpg      -> key=tropic-shell, order=2
    """
    name = Path(file_path).name
    stem = Path(name).stem.strip()

    # Format A: product-name__1 / product-name__2
    match_double = re.match(r"^(?P<base>.+?)__+(?P<order>\d+)$", stem)
    if match_double:
        base = match_double.group("base").strip()
        order = int(match_double.group("order"))
        return slugify(base), order

    # Format B: product name_5065 / product name-5065 / product name 5065
    # Only remove final numeric code if it has 3+ digits.
    match_code = re.match(r"^(?P<base>.+?)[\s_-]+(?P<order>\d{3,})$", stem)
    if match_code:
        base = match_code.group("base").strip()
        order = int(match_code.group("order"))
        return slugify(base), order

    # Fallback: use the full filename stem.
    return slugify(stem), 999999


def guess_mime_type(filename: str) -> str:
    mime, _ = mimetypes.guess_type(filename)
    if mime:
        return mime

    ext = Path(filename).suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "application/octet-stream"


def dataframe_to_csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig")


# =========================================================
# Shopify API helpers
# =========================================================

def get_admin_access_token(shop: str, client_id: str, client_secret: str):
    shop = validate_shop_domain(shop)

    url = f"https://{shop}/admin/oauth/access_token"

    payload = {
        "grant_type": "client_credentials",
        "client_id": str(client_id or "").strip(),
        "client_secret": str(client_secret or "").strip(),
    }

    response = requests.post(
        url,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=60,
    )

    try:
        data = response.json()
    except Exception:
        raise RuntimeError(f"Token request returned non-JSON response: {response.text[:500]}")

    if response.status_code >= 400:
        raise RuntimeError(f"Token request failed HTTP {response.status_code}: {data}")

    access_token = data.get("access_token")
    if not access_token:
        raise RuntimeError(f"No access_token returned: {data}")

    return access_token, data


def get_cached_token(shop: str, client_id: str, client_secret: str):
    """
    Store token in session_state so the app does not ask Shopify for a new token on every click.
    Shopify client-credentials token usually expires in about 24 hours.
    """
    cache_key = "shopify_access_token_cache"
    now = time.time()

    existing = st.session_state.get(cache_key)
    if existing:
        same_inputs = (
            existing.get("shop") == normalize_shop_domain(shop)
            and existing.get("client_id") == str(client_id or "").strip()
        )
        not_expired = existing.get("expires_at", 0) > now
        if same_inputs and not_expired:
            return existing["access_token"], existing.get("token_info", {})

    access_token, token_info = get_admin_access_token(shop, client_id, client_secret)
    expires_in = int(token_info.get("expires_in", 3600))
    st.session_state[cache_key] = {
        "shop": normalize_shop_domain(shop),
        "client_id": str(client_id or "").strip(),
        "access_token": access_token,
        "token_info": token_info,
        "expires_at": now + max(60, expires_in - 300),
    }
    return access_token, token_info


def shopify_graphql(shop: str, access_token: str, api_version: str, query: str, variables=None):
    shop = validate_shop_domain(shop)
    url = f"https://{shop}/admin/api/{api_version}/graphql.json"

    headers = {
        "X-Shopify-Access-Token": access_token,
        "Content-Type": "application/json",
    }

    response = requests.post(
        url,
        headers=headers,
        json={"query": query, "variables": variables or {}},
        timeout=120,
    )

    try:
        data = response.json()
    except Exception:
        raise RuntimeError(f"Shopify API returned non-JSON response: {response.text[:500]}")

    if response.status_code >= 400:
        raise RuntimeError(f"Shopify API HTTP {response.status_code}: {data}")

    if data.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {data['errors']}")

    return data.get("data", {})


def test_shopify_connection(shop: str, access_token: str, api_version: str):
    query = """
    query {
      shop {
        name
        myshopifyDomain
      }
    }
    """
    data = shopify_graphql(shop, access_token, api_version, query)
    return data["shop"]


def fetch_all_products(shop: str, access_token: str, api_version: str):
    query = """
    query Products($cursor: String) {
      products(first: 250, after: $cursor) {
        edges {
          cursor
          node {
            id
            handle
            title
            media(first: 1) {
              nodes {
                mediaContentType
                alt
                ... on MediaImage {
                  image {
                    url
                  }
                }
              }
            }
          }
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
    """

    products = []
    cursor = None

    while True:
        data = shopify_graphql(shop, access_token, api_version, query, {"cursor": cursor})
        product_data = data["products"]

        for edge in product_data["edges"]:
            node = edge["node"]
            first_image_url = ""
            media_nodes = node.get("media", {}).get("nodes", []) or []
            if media_nodes:
                try:
                    first_image_url = media_nodes[0].get("image", {}).get("url", "") or ""
                except Exception:
                    first_image_url = ""

            products.append(
                {
                    "id": node["id"],
                    "handle": node["handle"],
                    "title": node["title"],
                    "title_slug": slugify(node["title"]),
                    "first_image_url": first_image_url,
                }
            )

        if not product_data["pageInfo"]["hasNextPage"]:
            break

        cursor = product_data["pageInfo"]["endCursor"]

    return products


def staged_upload_image(shop: str, access_token: str, api_version: str, image_item: dict):
    mutation = """
    mutation stagedUploadsCreate($input: [StagedUploadInput!]!) {
      stagedUploadsCreate(input: $input) {
        stagedTargets {
          url
          resourceUrl
          parameters {
            name
            value
          }
        }
        userErrors {
          field
          message
        }
      }
    }
    """

    variables = {
        "input": [
            {
                "filename": image_item["filename"],
                "mimeType": image_item["mime_type"],
                "httpMethod": "POST",
                "resource": "PRODUCT_IMAGE",
            }
        ]
    }

    data = shopify_graphql(shop, access_token, api_version, mutation, variables)
    result = data["stagedUploadsCreate"]

    if result.get("userErrors"):
        raise RuntimeError(f"stagedUploadsCreate error: {result['userErrors']}")

    targets = result.get("stagedTargets") or []
    if not targets:
        raise RuntimeError("No staged upload target returned from Shopify.")

    target = targets[0]
    form_data = {param["name"]: param["value"] for param in target["parameters"]}

    files = {
        "file": (
            image_item["filename"],
            io.BytesIO(image_item["bytes"]),
            image_item["mime_type"],
        )
    }

    upload_response = requests.post(
        target["url"],
        data=form_data,
        files=files,
        timeout=240,
    )

    if upload_response.status_code not in {200, 201, 204}:
        raise RuntimeError(
            f"Image upload failed. HTTP {upload_response.status_code}: "
            f"{upload_response.text[:500]}"
        )

    return target["resourceUrl"]


def add_media_to_product(shop: str, access_token: str, api_version: str, product_id: str, media_inputs: list):
    """
    productCreateMedia is deprecated in Shopify docs, but still currently documented and
    directly adds media to an existing product. For this internal tool it keeps the flow simple.
    """
    mutation = """
    mutation productCreateMedia($productId: ID!, $media: [CreateMediaInput!]!) {
      productCreateMedia(productId: $productId, media: $media) {
        media {
          id
          alt
          mediaContentType
          ... on MediaImage {
            image {
              url
            }
          }
        }
        mediaUserErrors {
          field
          message
        }
        product {
          id
          handle
          title
        }
      }
    }
    """

    variables = {"productId": product_id, "media": media_inputs}
    data = shopify_graphql(shop, access_token, api_version, mutation, variables)
    result = data["productCreateMedia"]

    if result.get("mediaUserErrors"):
        raise RuntimeError(f"productCreateMedia error: {result['mediaUserErrors']}")

    return result


# =========================================================
# ZIP and matching helpers
# =========================================================

def load_images_from_zip_files(uploaded_zip_files):
    images = []

    for uploaded_zip in uploaded_zip_files:
        try:
            uploaded_zip.seek(0)
            with zipfile.ZipFile(uploaded_zip, "r") as zf:
                for info in zf.infolist():
                    file_path = info.filename

                    if info.is_dir():
                        continue

                    path_obj = Path(file_path)
                    filename = path_obj.name

                    if filename.startswith("."):
                        continue
                    if "__MACOSX" in file_path:
                        continue

                    ext = path_obj.suffix.lower()
                    if ext not in IMAGE_EXTENSIONS:
                        continue

                    file_bytes = zf.read(info)
                    key, order = parse_image_key_and_order(file_path)

                    images.append(
                        {
                            "zip_file": uploaded_zip.name,
                            "file_path": file_path,
                            "filename": filename,
                            "key": key,
                            "order": order,
                            "size_kb": round(len(file_bytes) / 1024, 2),
                            "mime_type": guess_mime_type(filename),
                            "bytes": file_bytes,
                        }
                    )

        except zipfile.BadZipFile:
            st.error(f"{uploaded_zip.name} is not a valid ZIP file.")
        except Exception as e:
            st.error(f"Failed to read {uploaded_zip.name}: {e}")

    return images


def build_product_match_plan(images, products):
    product_by_handle = {p["handle"]: p for p in products}

    title_slug_map = defaultdict(list)
    for p in products:
        title_slug_map[p["title_slug"]].append(p)

    raw_groups = defaultdict(list)
    for img in images:
        raw_groups[img["key"]].append(img)

    product_to_images = defaultdict(list)
    unmatched_rows = []
    ambiguous_rows = []

    for key, imgs in raw_groups.items():
        matched_product = None
        match_method = ""

        if key in product_by_handle:
            matched_product = product_by_handle[key]
            match_method = "Matched by Shopify handle"
        elif key in title_slug_map and len(title_slug_map[key]) == 1:
            matched_product = title_slug_map[key][0]
            match_method = "Matched by product title"
        elif key in title_slug_map and len(title_slug_map[key]) > 1:
            ambiguous_rows.append(
                {
                    "Image Key": key,
                    "Image Count": len(imgs),
                    "Reason": "Multiple Shopify products have the same/similar title slug",
                    "Possible Products": ", ".join([p["title"] for p in title_slug_map[key][:8]]),
                    "Files": ", ".join([i["filename"] for i in imgs[:8]]),
                }
            )
            continue
        else:
            unmatched_rows.append(
                {
                    "Image Key": key,
                    "Image Count": len(imgs),
                    "Reason": "No matching Shopify handle or product title",
                    "Files": ", ".join([i["filename"] for i in imgs[:8]]),
                }
            )
            continue

        for img in imgs:
            img_copy = dict(img)
            img_copy["matched_handle"] = matched_product["handle"]
            img_copy["matched_title"] = matched_product["title"]
            img_copy["matched_product_id"] = matched_product["id"]
            img_copy["match_method"] = match_method
            product_to_images[matched_product["handle"]].append(img_copy)

    plan_rows = []
    upload_plan = []

    for handle, imgs in product_to_images.items():
        imgs_sorted = sorted(imgs, key=lambda x: (x["order"], x["filename"]))

        product = {
            "id": imgs_sorted[0]["matched_product_id"],
            "handle": handle,
            "title": imgs_sorted[0]["matched_title"],
        }

        image_count = len(imgs_sorted)

        if image_count == 2:
            status = "OK - ready to upload"
        elif image_count < 2:
            status = "Need review - less than 2 images"
        else:
            status = "Need review - more than 2 images"

        plan_rows.append(
            {
                "Handle": handle,
                "Title": product["title"],
                "Image Count": image_count,
                "Status": status,
                "Images": ", ".join([i["filename"] for i in imgs_sorted]),
                "Match Method": imgs_sorted[0]["match_method"],
            }
        )

        upload_plan.append({"product": product, "images": imgs_sorted, "status": status})

    plan_df = pd.DataFrame(plan_rows).sort_values(["Status", "Title"]) if plan_rows else pd.DataFrame()
    unmatched_df = pd.DataFrame(unmatched_rows).sort_values("Image Key") if unmatched_rows else pd.DataFrame()
    ambiguous_df = pd.DataFrame(ambiguous_rows).sort_values("Image Key") if ambiguous_rows else pd.DataFrame()

    return upload_plan, plan_df, unmatched_df, ambiguous_df


# =========================================================
# Sidebar
# =========================================================

st.sidebar.header("Shopify API Settings")

def secret_exists(name: str) -> bool:
    return bool(str(get_secret(name, "")).strip())

def get_required_config_value(secret_name: str, label: str, placeholder: str = "", password: bool = False):
    secret_value = str(get_secret(secret_name, "")).strip()
    if secret_value:
        st.sidebar.success(f"{label}: loaded from secrets")
        return secret_value
    return st.sidebar.text_input(label, placeholder=placeholder, type="password" if password else "default")

shop_domain = get_required_config_value(
    "SHOPIFY_SHOP",
    "Shopify myshopify domain / store handle",
    placeholder="wkb1va-ze.myshopify.com 或 wkb1va-ze",
)

client_id = get_required_config_value(
    "SHOPIFY_CLIENT_ID",
    "Client ID",
    password=True,
)

client_secret = get_required_config_value(
    "SHOPIFY_CLIENT_SECRET",
    "Client Secret",
    password=True,
)

api_version = get_required_config_value(
    "SHOPIFY_API_VERSION",
    "API version",
    placeholder="2026-04",
) or "2026-04"

st.sidebar.caption("For public deployment, store Shopify credentials in Streamlit Secrets, not in GitHub.")
st.sidebar.caption("Your app should be installed and have read_products + write_products scopes.")

if st.sidebar.button("Test Shopify Connection"):
    if not shop_domain or not client_id or not client_secret:
        st.sidebar.error("Please enter shop domain/store handle, Client ID, and Client Secret, or set them in Secrets.")
    else:
        try:
            access_token, token_info = get_cached_token(shop_domain, client_id, client_secret)
            shop_info = test_shopify_connection(shop_domain, access_token, api_version)

            granted_scope = token_info.get("scope", "")
            st.sidebar.success(f"Connected: {shop_info['name']} / {shop_info['myshopifyDomain']}")
            if granted_scope:
                st.sidebar.caption(f"Granted scopes: {granted_scope}")

        except Exception as e:
            st.sidebar.error(str(e))


# =========================================================
# Step 1: Upload ZIP images
# =========================================================

st.subheader("1. Upload Image ZIP Files")

st.markdown(
    """
    图片命名示例：

    ```text
    Acai Bloom_5065.JPG
    Acai Bloom_5066.JPG
    Afterglow_5029.JPG
    Afterglow_5031.JPG
    Apricot Cream_5202.JPG
    Apricot Cream_5204.JPG
    ```

    程序会自动把最后的数字代码去掉，然后用前面的产品英文名去匹配 Shopify 的 `handle` 或 `title`。
    """
)

uploaded_zips = st.file_uploader(
    "Upload one or multiple ZIP files",
    type=["zip"],
    accept_multiple_files=True,
)

if not uploaded_zips:
    st.info("Upload your image ZIP file first.")
    st.stop()

images = load_images_from_zip_files(uploaded_zips)

if not images:
    st.error("No valid image files found in the uploaded ZIP files.")
    st.stop()

image_preview_df = pd.DataFrame(
    [
        {
            "ZIP": img["zip_file"],
            "File": img["filename"],
            "Matched Key From Filename": img["key"],
            "Order": img["order"],
            "Size KB": img["size_kb"],
            "MIME": img["mime_type"],
        }
        for img in images
    ]
)

st.success(f"Loaded {len(images):,} image files.")

with st.expander("Preview detected image filenames"):
    st.dataframe(image_preview_df, use_container_width=True)

    preview_count = min(8, len(images))
    if preview_count:
        st.markdown("#### Image preview")
        cols = st.columns(4)
        for idx, img in enumerate(images[:preview_count]):
            with cols[idx % 4]:
                st.image(img["bytes"], caption=img["filename"], use_container_width=True)


# =========================================================
# Step 2: Fetch products
# =========================================================

st.subheader("2. Fetch Shopify Products")

if "products" not in st.session_state:
    st.session_state["products"] = None

if st.button("Fetch Products from Shopify", type="primary"):
    if not shop_domain or not client_id or not client_secret:
        st.error("Please enter Shopify domain/store handle, Client ID, and Client Secret in the sidebar first.")
        st.stop()

    with st.spinner("Fetching Shopify products..."):
        try:
            access_token, token_info = get_cached_token(shop_domain, client_id, client_secret)
            products = fetch_all_products(shop_domain, access_token, api_version)
            st.session_state["products"] = products
            st.success(f"Fetched {len(products):,} Shopify products.")
        except Exception as e:
            st.error(str(e))
            st.stop()

products = st.session_state.get("products")

if not products:
    st.warning("Click `Fetch Products from Shopify` to continue.")
    st.stop()

products_df = pd.DataFrame(products)

with st.expander("Preview Shopify products"):
    st.dataframe(products_df[["handle", "title", "id"]].head(200), use_container_width=True)


# =========================================================
# Step 3: Match plan
# =========================================================

st.subheader("3. Match Images to Shopify Products")

upload_plan, plan_df, unmatched_df, ambiguous_df = build_product_match_plan(images, products)

if plan_df.empty:
    st.error("No images matched Shopify products.")
    if not unmatched_df.empty:
        st.dataframe(unmatched_df, use_container_width=True)
    st.stop()

ok_df = plan_df[plan_df["Status"] == "OK - ready to upload"] if not plan_df.empty else pd.DataFrame()
review_df = plan_df[plan_df["Status"] != "OK - ready to upload"] if not plan_df.empty else pd.DataFrame()

c1, c2, c3, c4 = st.columns(4)
c1.metric("Image files", f"{len(images):,}")
c2.metric("Matched products", f"{len(plan_df):,}")
c3.metric("Ready products", f"{len(ok_df):,}")
c4.metric("Need review", f"{len(review_df) + len(unmatched_df) + len(ambiguous_df):,}")

st.markdown("### Ready to upload")
st.dataframe(ok_df, use_container_width=True)

if not review_df.empty:
    with st.expander(f"Products needing review: {len(review_df):,}"):
        st.dataframe(review_df, use_container_width=True)

if not unmatched_df.empty:
    with st.expander(f"Unmatched image groups: {len(unmatched_df):,}"):
        st.dataframe(unmatched_df, use_container_width=True)

if not ambiguous_df.empty:
    with st.expander(f"Ambiguous image groups: {len(ambiguous_df):,}"):
        st.dataframe(ambiguous_df, use_container_width=True)

st.download_button(
    "Download match report CSV",
    data=dataframe_to_csv_bytes(plan_df),
    file_name="shopify_image_match_report.csv",
    mime="text/csv",
)

if not unmatched_df.empty:
    st.download_button(
        "Download unmatched report CSV",
        data=dataframe_to_csv_bytes(unmatched_df),
        file_name="shopify_unmatched_images.csv",
        mime="text/csv",
    )


# =========================================================
# Step 4: Upload
# =========================================================

st.subheader("4. Upload Images to Shopify")

ready_plan = [item for item in upload_plan if item["status"] == "OK - ready to upload"]

if not ready_plan:
    st.error("No ready products to upload. Please fix image naming/matching first.")
    st.stop()

st.warning("第一次建议只上传 2-3 个 product 测试。确认图片对应正确后，再批量上传。")

upload_mode = st.radio(
    "Upload mode",
    ["Test first N products", "Upload all ready products", "Paste specific handles"],
    horizontal=True,
)

selected_plan = []

if upload_mode == "Test first N products":
    n = st.number_input(
        "How many products to upload this time?",
        min_value=1,
        max_value=len(ready_plan),
        value=min(3, len(ready_plan)),
        step=1,
    )
    selected_plan = ready_plan[: int(n)]

elif upload_mode == "Upload all ready products":
    selected_plan = ready_plan

else:
    pasted_handles = st.text_area(
        "Paste handles, one per line",
        placeholder="acai-bloom\nafterglow\napricot-cream",
    )
    handle_set = {h.strip() for h in pasted_handles.splitlines() if h.strip()}
    selected_plan = [item for item in ready_plan if item["product"]["handle"] in handle_set]

selected_image_count = sum(len(item["images"]) for item in selected_plan)
st.write(f"Selected products to upload: **{len(selected_plan):,}**")
st.write(f"Selected images to upload: **{selected_image_count:,}**")

dry_run = st.checkbox("Dry run only — do not actually upload to Shopify", value=True)

confirm_text = st.text_input(
    "To actually upload, uncheck Dry run and type UPLOAD here",
    placeholder="UPLOAD",
)

sleep_seconds = st.number_input(
    "Delay between products, seconds",
    min_value=0.0,
    max_value=5.0,
    value=0.5,
    step=0.1,
)


if st.button("Start Upload", type="primary"):
    if not selected_plan:
        st.error("No products selected.")
        st.stop()

    if dry_run:
        dry_rows = []
        for item in selected_plan:
            product = item["product"]
            for img in item["images"]:
                dry_rows.append(
                    {
                        "Handle": product["handle"],
                        "Title": product["title"],
                        "Image": img["filename"],
                        "Status": "DRY RUN - not uploaded",
                    }
                )

        dry_df = pd.DataFrame(dry_rows)
        st.success("Dry run completed. Nothing was uploaded to Shopify.")
        st.dataframe(dry_df, use_container_width=True)

        st.download_button(
            "Download dry run report CSV",
            data=dataframe_to_csv_bytes(dry_df),
            file_name="shopify_image_upload_dry_run_report.csv",
            mime="text/csv",
        )
        st.stop()

    if confirm_text.strip() != "UPLOAD":
        st.error("Please type UPLOAD to confirm actual upload.")
        st.stop()

    if not shop_domain or not client_id or not client_secret:
        st.error("Shopify domain/store handle, Client ID, and Client Secret are required.")
        st.stop()

    try:
        access_token, token_info = get_cached_token(shop_domain, client_id, client_secret)
    except Exception as e:
        st.error(str(e))
        st.stop()

    results = []
    progress = st.progress(0)
    status_box = st.empty()

    total = len(selected_plan)

    for idx, item in enumerate(selected_plan, start=1):
        product = item["product"]
        product_handle = product["handle"]
        product_title = product["title"]
        product_id = product["id"]

        status_box.info(f"Uploading {idx}/{total}: {product_title} / {product_handle}")

        try:
            media_inputs = []

            for image_index, img in enumerate(item["images"], start=1):
                resource_url = staged_upload_image(shop_domain, access_token, api_version, img)

                alt_text = f"{product_title} - NailVesta press-on nails image {image_index}"

                media_inputs.append(
                    {
                        "alt": alt_text,
                        "mediaContentType": "IMAGE",
                        "originalSource": resource_url,
                    }
                )

                results.append(
                    {
                        "Handle": product_handle,
                        "Title": product_title,
                        "Image": img["filename"],
                        "Step": "Staged upload",
                        "Status": "Success",
                        "Message": resource_url,
                    }
                )

            add_result = add_media_to_product(
                shop_domain,
                access_token,
                api_version,
                product_id,
                media_inputs,
            )

            uploaded_urls = []
            for media in add_result.get("media", []) or []:
                try:
                    uploaded_urls.append(media.get("image", {}).get("url", ""))
                except Exception:
                    pass

            results.append(
                {
                    "Handle": product_handle,
                    "Title": product_title,
                    "Image": ", ".join([img["filename"] for img in item["images"]]),
                    "Step": "Add media to product",
                    "Status": "Success",
                    "Message": "; ".join(uploaded_urls),
                }
            )

        except Exception as e:
            results.append(
                {
                    "Handle": product_handle,
                    "Title": product_title,
                    "Image": ", ".join([img["filename"] for img in item["images"]]),
                    "Step": "Upload product images",
                    "Status": "Failed",
                    "Message": str(e),
                }
            )

        progress.progress(idx / total)
        time.sleep(float(sleep_seconds))

    result_df = pd.DataFrame(results)

    success_count = len(result_df[result_df["Status"] == "Success"]) if not result_df.empty else 0
    failed_count = len(result_df[result_df["Status"] == "Failed"]) if not result_df.empty else 0

    st.success("Upload process finished.")
    c1, c2 = st.columns(2)
    c1.metric("Success rows", success_count)
    c2.metric("Failed rows", failed_count)

    st.dataframe(result_df, use_container_width=True)

    st.download_button(
        "Download upload result report CSV",
        data=dataframe_to_csv_bytes(result_df),
        file_name="shopify_image_upload_result_report.csv",
        mime="text/csv",
    )
