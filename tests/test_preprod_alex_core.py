import json
import unittest
from preprod_alex_core import Refused, owner, parse, revision, project_memory, acquisition, messages

class AlexCoreTests(unittest.TestCase):
    def setUp(self):
        self.user=dict(id=1,email="lgd-r2-"+"a"*32+"@example.invalid",is_active=True,is_admin=False)
        self.profile={"coach_v2":{"context":{"startedAtISO":"project-A"}},
            "alex_business_project":{"business_memory_v4":{"revision":7,"deliverables":{"old":{"scope":"project-A","text":"old"}}}},
            "alex_conversation_v1":{"messages":[{"id":"m1","role":"assistant","content":"original","created_at":"2026-12-14T00:00:00Z"}]},
            "alex_dynamic_mission_v1":{"status":"active"}}
        self.raw=json.dumps(self.profile)
        self.rev=revision(self.raw)
        self.record={"scope":"project-A","text":"confirmed"}
    def write(self,**kwargs):
        params=dict(raw=self.raw,expected=self.rev,scope="project-A",kind="deliverables",event_id="new",record=self.record)
        return acquisition(**(params|kwargs))
    def test_owner(self):
        self.assertEqual(owner(self.user),1)
        for patch in [dict(id=True),dict(id=0),dict(is_admin=True),dict(is_active=False),dict(email="real@example.com")]:
            with self.assertRaises(Refused):
                owner(self.user|patch)
    def test_invalid_profiles(self):
        for raw in ["{","[]",'{"a":1,"a":2}','{"n":NaN}','{"n":1e999}',"x"*(2*1024*1024+1)]:
            with self.assertRaises(Refused):
                parse(raw)
    def test_additive_preservation(self):
        result=parse(self.write())
        self.assertEqual(result["alex_conversation_v1"],self.profile["alex_conversation_v1"])
        self.assertEqual(result["alex_dynamic_mission_v1"],self.profile["alex_dynamic_mission_v1"])
        self.assertEqual(project_memory(result)["revision"],8)
        self.assertEqual(project_memory(result)["deliverables"]["old"],project_memory(self.profile)["deliverables"]["old"])
        self.assertEqual(project_memory(result)["deliverables"]["new"],self.record)
    def test_stale_revision(self):
        with self.assertRaises(Refused):
            self.write(expected="0"*64)
    def test_wrong_project(self):
        with self.assertRaises(Refused):
            self.write(scope="project-B")
        with self.assertRaises(Refused):
            self.write(record={"scope":"project-B"})
    def test_immutable_event(self):
        with self.assertRaises(Refused):
            self.write(event_id="old")
    def test_idempotent_event(self):
        raw=self.write()
        self.assertEqual(self.write(raw=raw,expected=revision(raw)),raw)
    def test_unknown_kind(self):
        with self.assertRaises(Refused):
            self.write(kind="entrepreneur")
    def test_invalid_memory_shape(self):
        self.profile["alex_business_project"]["business_memory_v4"]=[]
        raw=json.dumps(self.profile)
        with self.assertRaises(Refused):
            self.write(raw=raw,expected=revision(raw))
    def test_archive_unchanged(self):
        self.assertEqual(messages(self.profile),messages(parse(self.write())))
    def test_duplicate_message(self):
        self.profile["alex_conversation_v1"]["messages"]*=2
        with self.assertRaises(Refused):
            messages(self.profile)
    def test_invalid_message(self):
        self.profile["alex_conversation_v1"]["messages"][0]["role"]="system"
        with self.assertRaises(Refused):
            messages(self.profile)
    def test_empty_profile_read(self):
        self.assertEqual(project_memory(parse("{}")),{})
        self.assertEqual(messages(parse("{}")),[])
