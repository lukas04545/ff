"""Every Rust Console Edition console command the bot itself uses – as a reference for the management AI.

Built from the server's own settings (kick/ban/kit/give templates can be changed there) and the documented defaults
of the features (Custom zones, entity spawning, teleports, teams …), so the AI knows the exact syntax instead of
guessing. The AI runs them with run_console_command / run_console_loop (the admin confirms).
"""
from __future__ import annotations

# (group, [(command, what it does)]) – {placeholders} are filled in by the AI
STATIC = [
    ("Server info", [
        ("status", "players online with their details"),
        ("playerlist", "players online (JSON list)"),
        ("serverinfo", "server name, players, max players, queue, FPS, uptime …"),
        ("users", "connected users"),
        ("bans", "banned players"),
        ("server.seed", "the map seed"), ("server.worldsize", "the map size in metres"),
        ("server.save", "saves the world"),
    ]),
    ("Chat", [
        ('say "{text}"', "message to everyone in game chat"),
    ]),
    ("Players: position, teleport, kill", [
        ('server.printpos "{name}"', "a player's current position – the answer has (x, y, z)"),
        ('global.teleportpos ({x},{y},{z}) "{name}"', "teleports a player to coordinates (get them with printpos)"),
        ('global.killplayer "{name}"', "kills a player"),
    ]),
    ("Items", [
        ("ITEM_GIVE", "gives a player an item (shortname from find_item, e.g. rifle.ak, wood, lowgradefuel)"),
    ]),
    ("Kits (the server's own in-game kits)", [
        ("kit list", "all kits"),
        ('kit info "{kit}"', "a kit's items"),
        ("KIT_GIVE", "gives a kit to one player"),
        ("KIT_GIVE_GROUP", "gives a kit to a group"),
        ("KIT_GIVE_ALL", "gives a kit to everyone online"),
        ("KIT_ADD", "adds an item to a kit (container Belt / Wear / Main, condition 100)"),
        ("KIT_REMOVE", "removes item number {id} from a kit (ids from kit info)"),
    ]),
    ("Entities (spawning)", [
        ("entity.spawn {entity} {x},{y},{z}", "spawns an entity at coordinates (documented form; the server takes an "
                                              "unknown name WITHOUT an error, so use exact names)"),
        ("entity.spawnatpos {entity} {x},{y},{z}", "other form, only if entity.spawn answers with an error"),
        ("names that work", "minicopter.entity, scraptransporthelicopter, attackhelicopter.entity, testridablehorse, "
                            "vendingmachine.deployed (a map marker) – spawn 3-4 m beside a player (printpos first)"),
    ]),
    ("Custom zones", [
        ('zones.createcustomzone "{zone}" ({x},{y},{z}) {rotation} Sphere {radius} {pvp} {npc_damage} {radiation} '
         '{building_damage} {building}', "creates a zone; flags are 1/0. A box: Box (width,height,length) instead "
                                          "of Sphere {radius}"),
        ('zones.editcustomzone "{zone}" {property} {value}', "changes a zone: showarea 1, color (r,g,b), "
                                                             "showchatmessage 1, entermessage \"text\", "
                                                             "allowbuildingdamage 0/1, allowbuilding 0/1"),
        ('zones.deletecustomzone "{zone}"', "deletes a zone"),
    ]),
    ("Teams", [
        ("relationshipmanager.teaminfoall", "every team with leader and members"),
        ('relationshipmanager.findplayerteam "{name}"', "the team of one player"),
        ("relationshipmanager.logteamactions 1", "team joins/leaves appear in the log"),
    ]),
    ("World", [
        ("env.time {hour}", "sets the time of day, e.g. env.time 12"),
        ("rf.listboardcaster", "the RF broadcasters (raid alarms) on the map"),
    ]),
    ("Moderation", [
        ("KICK", "kicks a player"), ("BAN", "bans a player"), ("UNBAN", "unbans a player"),
    ]),
]


def reference(cfg) -> str:
    """The command list for the AI's prompt, with this server's own templates filled in."""
    templates = {
        "ITEM_GIVE": getattr(cfg, "item_give_template", 'inventory.giveto "{name}" "{item}" {amount}'),
        "KIT_GIVE": getattr(cfg, "kit_give_template", 'kit givetoplayer "{kit}" "{name}"'),
        "KIT_GIVE_GROUP": getattr(cfg, "kit_give_group_template", 'kit givetogroup "{kit}" "{group}"'),
        "KIT_GIVE_ALL": getattr(cfg, "kit_give_all_template", 'kit giveall "{kit}"'),
        "KIT_ADD": getattr(cfg, "kit_add_template",
                           'kit add "{kit}" "{item}" "{amount}" "{condition}" "{container}"'),
        "KIT_REMOVE": getattr(cfg, "kit_remove_template", 'kit remove "{kit}" "{id}"'),
        "KICK": getattr(cfg, "kick_template", 'kick "{name}"'),
        "BAN": getattr(cfg, "ban_template", 'banid "{name}"'),
        "UNBAN": getattr(cfg, "unban_template", 'unbanid "{name}"'),
    }
    lines = []
    for group, commands in STATIC:
        lines.append(f"{group}:")
        for command, what in commands:
            lines.append(f"  {templates.get(command, command)} – {what}")
    return "\n".join(lines)
