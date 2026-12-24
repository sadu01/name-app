# Hotel Management API — Frontend Handoff

The backend is a FastAPI CRUD API backed by PostgreSQL. It now includes bearer-token authentication and owner-only write access. It does not include a hotel-management frontend.

## Local setup

Configure `.env` (do not commit it):

```env
HOTEL_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/hotel_mangement
HOTEL_JWT_SECRET_KEY=<random secret of at least 32 bytes>
FRONTEND_ORIGINS=http://localhost:5500,http://127.0.0.1:5500,http://localhost:3000,http://127.0.0.1:3000
```

Generate a signing key locally and keep it private:

```bash
./.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Apply the hotel-user migration:

```bash
./.venv/bin/python -m alembic -c hotel_alembic.ini upgrade head
```

Provision the owner account; the command securely prompts for a password and confirmation. No default password is built into the app:

```bash
./.venv/bin/python -m scripts.create_hotel_user \
  --name "Sadu Pavan" \
  --email sadupavan00@gmail.com \
  --role owner
```

Only one owner account can exist. Additional read-only accounts can be provisioned by an operator using the same command with `--role user`; public registration is not available.

Start the API:

```bash
./.venv/bin/python -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

Local base URL: `http://127.0.0.1:8000`

- Interactive API documentation: `/docs`
- OpenAPI JSON: `/openapi.json`
- Database health check: `GET /api/health/database`

The health check is public and returns the connected database name. Resource data endpoints require a valid account token.

## Authentication and permissions

### Login

`POST /api/auth/login` accepts JSON:

```json
{
  "email": "sadupavan00@gmail.com",
  "password": "<the password set during owner provisioning>"
}
```

Success response:

```json
{
  "access_token": "<JWT>",
  "token_type": "bearer",
  "expires_in": 1800,
  "account": {
    "id": 1,
    "name": "Sadu Pavan",
    "email": "sadupavan00@gmail.com",
    "role": "owner"
  }
}
```

Send the token with every protected request:

```http
Authorization: Bearer <access_token>
```

`GET /api/auth/me` returns the authenticated account. Access tokens expire after 30 minutes. There is no refresh, logout, or public registration endpoint; after expiration, sign in again.
Passwords must be at least 12 characters. Use HTTPS in deployed environments; bearer tokens must not be sent over plain HTTP outside local development.

### Access matrix

| Caller | Read (`GET`) | Create (`POST`) | Update (`PUT`) | Delete (`DELETE`) |
|---|---:|---:|---:|---:|
| Owner | Yes | Yes | Yes | Yes |
| Read-only user | Yes | No (`403`) | No (`403`) | No (`403`) |
| Unauthenticated | No (`401`) | No (`401`) | No (`401`) | No (`401`) |

This permission rule applies to all hotel resources: branches, tables, customers, menu items, staff, orders, order items, payments, and chef/menu assignments. Authentication failures return `401`; an authenticated non-owner attempting a write receives `403`. Login attempts are rate-limited to 10 attempts per 5 minutes per process/client IP.

## Hotel resources

Each resource has `GET` list, `GET` by ID, `POST`, `PUT`, and `DELETE` routes. `PUT` accepts partial updates. Successful list responses are JSON arrays; deletes return `204` with no body.

| Resource | Collection path | Single-record path |
|---|---|---|
| Branches | `/api/branch` | `/api/branch/{branch_id}` |
| Tables | `/api/tables` | `/api/tables/{table_id}` |
| Customers | `/api/customers` | `/api/customers/{customer_id}` |
| Menu items | `/api/menu` | `/api/menu/{menu_id}` |
| Staff | `/api/staff` | `/api/staff/{staff_id}` |
| Orders | `/api/orders` | `/api/orders/{order_id}` |
| Order items | `/api/order_items` | `/api/order_items/{order_id}/{menu_id}` |
| Payments | `/api/payments` | `/api/payments/{payment_id}` |
| Chef/menu assignments | `/api/cheff_items` | `/api/cheff_items/{staff_id}/{menu_id}` |

The `cheff_items` spelling is the actual API path.

### Create payload fields

| Resource | Fields |
|---|---|
| Branch | `branch_id`, `branch_name`, `branch_address`, `branch_number` (all required; `branch_number` is unique) |
| Table | `table_number`, `table_capacity` (required); `branch_id` (optional) |
| Customer | `customer_name` (optional) |
| Menu item | `name_of_the_item`, `price`, `category` (all optional) |
| Staff | `staff_salary`, `staff_branch` (required); `staff_name`, `staff_role` (optional) |
| Order | `table_id` (required and unique); `customer_id`, `order_taken`, `order_date`, `order_status` (optional) |
| Order item | `order_id`, `menu_id`, `menu_price` (required); `quantity` (defaults to `1`); `total_price` (optional) |
| Payment | `payment_method` (required); `order_id`, `total_amount`, `payment_status` (optional) |
| Chef/menu assignment | `staff_id`, `menu_id` (both required) |

Enum values:

- `staff_role`: `cheff`, `waiter`, `cashier`, `manager`
- `order_status`: `preparing`, `ready`, `cancelled`, `completed`
- `payment_status`: `pending`, `completed`, `cancelled`

Collection endpoints support `limit` (default `100`, maximum `1000`), `offset` (default `0`), and exact-match filters by column name, such as `GET /api/orders?order_status=ready`.

## Browser integration

The default CORS origins are `localhost` and `127.0.0.1` on ports `3000` and `5500`; additional origins can be listed in `FRONTEND_ORIGINS`. The API allows the `Authorization` and `Content-Type` headers. Credentials/cookies are not used.

Example:

```js
const API_BASE_URL = "http://127.0.0.1:8000";

async function apiRequest(path, token, options = {}) {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail ?? `API request failed (${response.status})`);
  }

  return response.status === 204 ? null : response.json();
}
```

## Verification

Hotel API tests:

```bash
./.venv/bin/python -m pytest -q tests/test_hotel_api.py
```

They cover CRUD behavior, login, authenticated reads, owner-only writes, and CORS authorization headers.
