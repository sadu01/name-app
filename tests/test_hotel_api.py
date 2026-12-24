import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from hotel_database import get_hotel_db
from main import app
from auth import hash_password
from models import HotelBase, HotelUser


@pytest.fixture
def hotel_client(client: TestClient):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    HotelBase.metadata.create_all(bind=engine)
    test_session = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    def override_get_hotel_db():
        db = test_session()
        try:
            yield db
        finally:
            db.close()

    previous_override = app.dependency_overrides.get(get_hotel_db)
    app.dependency_overrides[get_hotel_db] = override_get_hotel_db
    try:
        yield client
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_hotel_db, None)
        else:
            app.dependency_overrides[get_hotel_db] = previous_override
        engine.dispose()


@pytest.fixture
def owner_client(hotel_client):
    owner = _create_test_account("owner@example.com", "owner")
    response = hotel_client.post(
        "/api/auth/login",
        json={"email": owner.email, "password": "test-password-with-32-bytes"},
    )
    assert response.status_code == 200
    hotel_client.headers.update(
        {"Authorization": f"Bearer {response.json()['access_token']}"}
    )
    try:
        yield hotel_client
    finally:
        hotel_client.headers.pop("Authorization", None)


def test_hotel_routers_registered_and_cors_allows_local_frontends(hotel_client):
    schema = hotel_client.get("/openapi.json").json()
    paths = schema["paths"]
    assert schema["info"]["title"] == "Hotel Management API"
    assert hotel_client.get("/docs").status_code == 200
    assert set(paths) == {
        "/",
        "/api/auth/login",
        "/api/auth/me",
        "/api/health/database",
        "/api/branch",
        "/api/branch/{branch_id}",
        "/api/cheff_items",
        "/api/cheff_items/{staff_id}/{menu_id}",
        "/api/customers",
        "/api/customers/{customer_id}",
        "/api/menu",
        "/api/menu/{menu_id}",
        "/api/order_items",
        "/api/order_items/{order_id}/{menu_id}",
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/payments",
        "/api/payments/{payment_id}",
        "/api/staff",
        "/api/staff/{staff_id}",
        "/api/tables",
        "/api/tables/{table_id}",
    }
    resources = (
        "branch",
        "cheff_items",
        "customers",
        "menu",
        "order_items",
        "orders",
        "payments",
        "staff",
        "tables",
    )
    for resource in resources:
        assert f"/api/{resource}" in paths
        assert {"get", "post"} <= paths[f"/api/{resource}"].keys()

    assert "/api/cheff_items/{staff_id}/{menu_id}" in paths
    assert "/api/order_items/{order_id}/{menu_id}" in paths
    preflight = hotel_client.options(
        "/api/customers",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "authorization" in preflight.headers["access-control-allow-headers"].lower()


def test_all_hotel_crud_and_validation_use_isolated_database(owner_client):
    branch = owner_client.post(
        "/api/branch",
        json={
            "branch_id": 1,
            "branch_name": "Central",
            "branch_address": "1 Main Street",
            "branch_number": 10,
        },
    )
    assert branch.status_code == 201
    assert owner_client.get("/api/branch/1").json()["branch_id"] == 1
    assert owner_client.put("/api/branch/1", json={"branch_name": "Downtown"}).json()[
        "branch_name"
    ] == "Downtown"

    second_branch = owner_client.post(
        "/api/branch",
        json={
            "branch_id": 2,
            "branch_name": "West",
            "branch_address": "2 Main Street",
            "branch_number": 20,
        },
    )
    assert second_branch.status_code == 201
    filtered = owner_client.get("/api/branch", params={"branch_number": 20})
    assert [row["branch_id"] for row in filtered.json()] == [2]
    page = owner_client.get("/api/branch", params={"limit": 1, "offset": 1})
    assert [row["branch_id"] for row in page.json()] == [2]
    assert owner_client.get("/api/branch", params={"no_such_column": "1"}).status_code == 422
    assert owner_client.get("/api/branch", params={"branch_id": "not-an-int"}).status_code == 422
    assert owner_client.post("/api/branch", json={"branch_id": 3}).status_code == 422
    assert (
        owner_client.put("/api/branch/1", json={"branch_id": 99}).status_code
        == 422
    )
    assert (
        owner_client.post(
            "/api/branch",
            json={
                "branch_id": 3,
                "branch_name": "Duplicate",
                "branch_address": "3 Main Street",
                "branch_number": 10,
            },
        ).status_code
        == 409
    )
    assert owner_client.get("/api/branch/999").status_code == 404

    customer = owner_client.post("/api/customers", json={"customer_name": "Ada"})
    assert customer.status_code == 201
    customer_id = customer.json()["customer_id"]
    assert owner_client.get(f"/api/customers/{customer_id}").status_code == 200
    assert owner_client.put(
        f"/api/customers/{customer_id}", json={"customer_name": "Ada Lovelace"}
    ).json()["customer_name"] == "Ada Lovelace"
    assert owner_client.get("/api/customers/999").status_code == 404

    menu = owner_client.post(
        "/api/menu",
        json={"name_of_the_item": "Soup", "price": 12, "category": "food"},
    )
    assert menu.status_code == 201
    menu_id = menu.json()["menu_id"]
    assert owner_client.get(f"/api/menu/{menu_id}").status_code == 200
    assert owner_client.put(
        f"/api/menu/{menu_id}", json={"price": 14}
    ).json()["price"] == 14

    invalid_staff = owner_client.post(
        "/api/staff",
        json={"staff_salary": 50000, "staff_branch": 999},
    )
    assert invalid_staff.status_code == 409
    staff = owner_client.post(
        "/api/staff",
        json={
            "staff_name": "Chef",
            "staff_role": "cheff",
            "staff_salary": 50000,
            "staff_branch": 1,
        },
    )
    assert staff.status_code == 201
    staff_id = staff.json()["staff_id"]
    assert owner_client.get(f"/api/staff/{staff_id}").status_code == 200
    assert owner_client.put(
        f"/api/staff/{staff_id}", json={"staff_salary": 51000}
    ).json()["staff_salary"] == 51000

    table = owner_client.post(
        "/api/tables",
        json={"table_number": 101, "table_capacity": 4, "branch_id": 1},
    )
    assert table.status_code == 201
    table_id = table.json()["table_id"]
    assert owner_client.get(f"/api/tables/{table_id}").status_code == 200
    assert owner_client.put(
        f"/api/tables/{table_id}", json={"table_capacity": 6}
    ).json()["table_capacity"] == 6

    order = owner_client.post(
        "/api/orders",
        json={
            "customer_id": customer_id,
            "order_taken": staff_id,
            "table_id": table_id,
            "order_status": "preparing",
        },
    )
    assert order.status_code == 201
    order_id = order.json()["order_id"]
    assert owner_client.get(f"/api/orders/{order_id}").status_code == 200
    assert owner_client.put(
        f"/api/orders/{order_id}", json={"order_status": "ready"}
    ).json()["order_status"] == "ready"
    assert owner_client.post(
        "/api/orders",
        json={"table_id": table_id, "order_status": "not-a-status"},
    ).status_code == 422

    order_item = owner_client.post(
        "/api/order_items",
        json={
            "order_id": order_id,
            "menu_id": menu_id,
            "quantity": 2,
            "menu_price": 14,
            "total_price": "28.00",
        },
    )
    assert order_item.status_code == 201
    assert owner_client.get(f"/api/order_items/{order_id}/{menu_id}").status_code == 200
    assert owner_client.put(
        f"/api/order_items/{order_id}/{menu_id}", json={"quantity": 3}
    ).json()["quantity"] == 3
    assert owner_client.get("/api/order_items/999/999").status_code == 404

    cheff_item = owner_client.post(
        "/api/cheff_items", json={"staff_id": staff_id, "menu_id": menu_id}
    )
    assert cheff_item.status_code == 201
    assert owner_client.get(f"/api/cheff_items/{staff_id}/{menu_id}").status_code == 200
    assert owner_client.put(
        f"/api/cheff_items/{staff_id}/{menu_id}", json={}
    ).status_code == 200

    payment = owner_client.post(
        "/api/payments",
        json={
            "order_id": order_id,
            "total_amount": "28.00",
            "payment_method": "card",
            "payment_status": "pending",
        },
    )
    assert payment.status_code == 201
    payment_id = payment.json()["payment_id"]
    assert owner_client.get(f"/api/payments/{payment_id}").status_code == 200
    assert owner_client.put(
        f"/api/payments/{payment_id}", json={"payment_status": "completed"}
    ).json()["payment_status"] == "completed"
    assert owner_client.delete(f"/api/branch/1").status_code == 409

    collections_and_filters = (
        ("/api/branch", {"branch_number": 20}),
        ("/api/cheff_items", {"staff_id": staff_id}),
        ("/api/customers", {"customer_name": "Ada Lovelace"}),
        ("/api/menu", {"name_of_the_item": "Soup"}),
        ("/api/order_items", {"order_id": order_id}),
        ("/api/orders", {"order_status": "ready"}),
        ("/api/payments", {"payment_status": "completed"}),
        ("/api/staff", {"staff_role": "cheff"}),
        ("/api/tables", {"table_number": 101}),
    )
    for path, filters in collections_and_filters:
        response = owner_client.get(path)
        assert response.status_code == 200
        assert response.json()
        filtered_response = owner_client.get(path, params=filters)
        assert filtered_response.status_code == 200
        assert len(filtered_response.json()) == 1

    assert owner_client.delete(f"/api/payments/{payment_id}").status_code == 204
    assert owner_client.delete(f"/api/order_items/{order_id}/{menu_id}").status_code == 204
    assert owner_client.delete(f"/api/cheff_items/{staff_id}/{menu_id}").status_code == 204
    assert owner_client.delete(f"/api/orders/{order_id}").status_code == 204
    assert owner_client.get(f"/api/orders/{order_id}").status_code == 404
    assert owner_client.delete(f"/api/staff/{staff_id}").status_code == 204
    assert owner_client.delete(f"/api/tables/{table_id}").status_code == 204
    assert owner_client.delete(f"/api/menu/{menu_id}").status_code == 204
    assert owner_client.delete(f"/api/customers/{customer_id}").status_code == 204
    assert owner_client.delete("/api/branch/2").status_code == 204
    assert owner_client.delete("/api/branch/999").status_code == 404


def _create_test_account(email: str, role: str) -> HotelUser:
    db_dependency = app.dependency_overrides[get_hotel_db]
    session_generator = db_dependency()
    db = next(session_generator)
    try:
        account = HotelUser(
            name="Test Account",
            email=email,
            password_hash=hash_password("test-password-with-32-bytes"),
            role=role,
        )
        db.add(account)
        db.commit()
        db.refresh(account)
        return account
    finally:
        session_generator.close()


def test_hotel_api_requires_login_and_login_returns_safe_account(hotel_client):
    protected_read = hotel_client.get("/api/menu")
    assert protected_read.status_code == 401

    account = _create_test_account("reader@example.com", "user")
    bad_login = hotel_client.post(
        "/api/auth/login",
        json={"email": account.email, "password": "wrong-password-123"},
    )
    assert bad_login.status_code == 401
    assert bad_login.json()["detail"] == "Invalid email or password"

    response = hotel_client.post(
        "/api/auth/login",
        json={"email": account.email, "password": "test-password-with-32-bytes"},
    )
    assert response.status_code == 200
    token = response.json()["access_token"]
    assert response.json()["account"] == {
        "id": account.id,
        "name": "Test Account",
        "email": account.email,
        "role": "user",
    }

    headers = {"Authorization": f"Bearer {token}"}
    assert hotel_client.get("/api/auth/me", headers=headers).json()["email"] == account.email
    assert hotel_client.get("/api/menu", headers=headers).json() == []
    assert response.headers["cache-control"] == "no-store"


def test_only_owner_can_mutate_hotel_resources(hotel_client):
    owner = _create_test_account("owner@example.com", "owner")
    reader = _create_test_account("reader@example.org", "user")

    def login(email: str):
        response = hotel_client.post(
            "/api/auth/login",
            json={"email": email, "password": "test-password-with-32-bytes"},
        )
        assert response.status_code == 200
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    owner_headers = login(owner.email)
    reader_headers = login(reader.email)

    payload = {
        "name_of_the_item": "Tea",
        "price": 4,
        "category": "Drinks",
    }
    assert hotel_client.post("/api/menu", json=payload).status_code == 401
    assert hotel_client.post(
        "/api/menu", json=payload, headers=reader_headers
    ).status_code == 403
    assert hotel_client.put(
        "/api/menu/999", json={"price": 5}, headers=reader_headers
    ).status_code == 403
    assert hotel_client.delete("/api/menu/999", headers=reader_headers).status_code == 403

    created = hotel_client.post("/api/menu", json=payload, headers=owner_headers)
    assert created.status_code == 201
    assert hotel_client.get("/api/menu").status_code == 401
    assert hotel_client.get("/api/menu", headers=reader_headers).status_code == 200
    assert hotel_client.delete(
        f"/api/menu/{created.json()['menu_id']}", headers=owner_headers
    ).status_code == 204


def test_database_allows_only_one_owner_account(hotel_client):
    _create_test_account("owner@example.com", "owner")
    with pytest.raises(IntegrityError):
        _create_test_account("second-owner@example.com", "owner")
