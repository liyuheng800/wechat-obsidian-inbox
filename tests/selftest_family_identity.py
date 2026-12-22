"""使用影子家庭测试账号绑定，不读取真实微信配置。"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import Database
from domains.identity import IdentityService
from domains.family_identity import FamilyIdentity


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp))
        ids = IdentityService(db)
        hid = ids.household_id
        ids.upsert_member("adult", "家人", role="member")
        assert ids.resolve_actor_role("me") == "guest"
        auth = FamilyIdentity(db, hid, "weixin", {"bindings": {"U2": "adult", "U3": "kid"}})
        assert not auth.resolve("me", "U1", "W")
        assert not auth.resolve("U3", "U1", "W")
        assert not auth.resolve("U1", "", "W")
        owner = auth.resolve("U1", "U1", "W")
        other = auth.resolve("U2", "U1", "W")
        assert owner.owner and not other.owner
        assert owner.message_id("1") != other.message_id("1")
        assert not auth.resolve("U4", "U4", "W")
        ids.upsert_member("adult", "改名")
        assert auth.resolve("U2", "U1", "W") == other
        assert not ids.remove_member("adult")[0]
        assert not FamilyIdentity(db, hid, "weixin", {}).resolve("U2", "U1", "W")
        with db.tx() as conn:
            conn.execute("UPDATE schema_meta SET value='9.9' WHERE key='schema_version'")
        with Database(Path(tmp)).read() as conn:
            assert conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == "9.9"
        print("✓ 家庭账号绑定、成员隔离、重绑保护、撤销授权与版本保留")


if __name__ == "__main__":
    main()
