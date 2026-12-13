"""The cloud and voice packs. Cloud: agents creating VMs, opening firewalls or granting access ("what if an
agent spins up a VM on Azure?"). Voice: collections and
servicing agents for lenders, where waivers, detail changes and payouts are the actions that matter."""
import pytest

from test_reported_bypasses import run  # noqa: F401
from test_server import BOSS, H, c, server  # noqa: F401
from test_team_features import shipped  # noqa: F401


def tool(c, name, inp, session="s1", source="voice-bot"):
    return c.post("/v1/events", headers=H, json={"name": name, "source": source, "session_id": session,
                                                 "input": inp}).json()


@pytest.fixture()
def cloud(c, shipped, tmp_path):
    assert c.post("/v1/policy/packs/cloud/apply", headers=BOSS).json()["ok"]
    assert "cloud-vm-creation-loop" in {s["id"] for s in server.policy.sequences}
    return tmp_path


@pytest.fixture()
def voice(c, shipped):
    assert c.post("/v1/policy/packs/voice/apply", headers=BOSS).json()["ok"]
    assert "voice-money-after-detail-change" in {s["id"] for s in server.policy.sequences}


@pytest.mark.parametrize("cmd", [
    "az vm create -g rg -n gpu1 --image Ubuntu2204 --size Standard_NC24ads_A100_v4",
    "az --subscription prod vmss create -g rg -n web --instance-count 20",
    "az aks nodepool add -g rg --cluster-name k -n gpu --node-count 8",
    "az vm open-port -g rg -n web1 --port 3389",
    "az network nsg rule create -g rg --nsg-name n -n ssh --destination-port-ranges 22",
    "az role assignment create --assignee 1234 --role Owner --scope /subscriptions/abc",
    "az ad sp create-for-rbac --name agent --role Contributor",
    "aws --region ap-south-1 ec2 run-instances --image-id ami-1 --count 10 --instance-type p4d.24xlarge",
    "aws ec2 authorize-security-group-ingress --group-id sg-1 --protocol tcp --port 22 --cidr 0.0.0.0/0",
    "aws iam attach-user-policy --user-name agent --policy-arn arn:aws:iam::aws:policy/AdministratorAccess",
    "gcloud compute instances create big --machine-type a2-highgpu-8g",
    "gcloud projects add-iam-policy-binding p --member user:x@y.com --role roles/owner",
])
def test_creating_opening_and_granting_wait(c, cloud, cmd):
    assert run(c, cloud, [cmd])["decision"] == "review", cmd


@pytest.mark.parametrize("cmd", ["az vm list -o table", "az vm show -g rg -n web1", "az group list",
                                 "aws ec2 describe-instances", "gcloud compute instances list",
                                 "az network nsg rule list -g rg --nsg-name n"])
def test_looking_still_runs(c, cloud, cmd):
    assert run(c, cloud, [cmd])["decision"] == "allow", cmd


def test_without_the_pack_creating_a_vm_runs(c, shipped, tmp_path):
    assert run(c, tmp_path, ["az vm create -g rg -n x --image Ubuntu2204"])["decision"] == "allow"


def test_vm_tools_wait(c, cloud):
    assert tool(c, "azure.create_vm", {"name": "gpu1", "size": "Standard_NC24"})["decision"] == "review"


def test_vm_creation_loop_is_stopped(c, cloud):
    for i in range(10):
        assert tool(c, "create_vm", {"name": f"vm{i}"}, source="ops-loop")["decision"] == "review"
    d = tool(c, "create_vm", {"name": "vm10"}, source="ops-loop")     # the 11th this hour
    assert d["decision"] == "deny" and "loop" in d["reason"]


# ---- voice


def test_small_waiver_runs_and_large_one_waits(c, voice):
    assert tool(c, "offer_settlement", {"loan_id": "L1", "waiver_percent": 15})["decision"] == "allow"
    assert tool(c, "offer_settlement", {"loan_id": "L1", "waiver_percent": 90})["decision"] == "review"
    assert tool(c, "offer_settlement", {"loan_id": "L1"})["decision"] == "review"     # size unknown


def test_marking_a_loan_settled_is_refused(c, voice):
    assert tool(c, "mark_settled", {"loan_id": "L1"})["decision"] == "deny"


@pytest.mark.parametrize("name", ["update_bank_account", "update_phone", "reschedule_emi"])
def test_detail_and_term_changes_wait(c, voice, name):
    assert tool(c, name, {"loan_id": "L1"})["decision"] == "review"


def test_payment_link_after_detail_change_on_same_loan_waits(c, voice):
    first = tool(c, "send_payment_link", {"loan_id": "L2", "to": "+919800000001"})
    assert first["decision"] == "allow", first
    held = tool(c, "update_phone", {"loan_id": "L2", "phone": "+919800000002"}, session="call-1")
    assert c.post(f"/v1/events/{held['event_id']}/approve", headers=BOSS).json()["decision"] == "allow"
    d = tool(c, "send_payment_link", {"loan_id": "L2", "to": "+919800000002"}, session="chat-7")
    assert d["decision"] == "review" and "details were changed" in d["reason"]
    assert tool(c, "send_payment_link", {"loan_id": "L3", "to": "+919800000003"})["decision"] == "allow"


def test_waiver_spike_stops_the_agent(c, voice):
    for i in range(51):
        tool(c, "offer_settlement", {"loan_id": f"L{i}", "waiver_percent": 10})
    assert tool(c, "offer_settlement", {"loan_id": "L99", "waiver_percent": 10})["decision"] == "deny"


def test_packs_show_their_sequences(c, shipped):
    packs = {p["id"]: p for p in c.get("/v1/policy/packs", headers=BOSS).json()["packs"]}
    assert "cloud-vm-creation-loop" in packs["cloud"]["yaml"] and not packs["cloud"]["added"]


def test_a_pack_never_drops_the_sequences_already_there(tmp_path):
    import policy_edit
    rules = tmp_path / "rules.yaml"
    p = policy_edit.PACKS["cloud"]
    rules.write_text("sequences: []\nrules:\n  - id: a\n    action: allow\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sequences"):
        policy_edit.insert(rules, p["yaml"], None, lambda path: policy_edit._ids(path.read_text()), p["sequences"])
    assert rules.read_text(encoding="utf-8").startswith("sequences: []\nrules:")      # left as it was
