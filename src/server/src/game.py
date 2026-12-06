from typing import TYPE_CHECKING

from shared.commands import (
    Command,
    CreateObject,
    CreateObjects,
    Login,
    MoveObject,
    PlayerHit,
    PlayerLogout,
    PlayerRevive,
    PlayerShoot,
    SendMap,
    ServerError,
    UpdateScore,
    YourID,
)
from shared.constants import Team

from src.bot import Bot

if TYPE_CHECKING:
    from .server.base import BaseConnection, BaseServerHandler

from .actions import (
    create_player,
    increase_score,
    move_player,
    restart_round,
    revive_player,
    shoot_action,
)
from .exceptions import (
    BlockedPosition,
    CantMove,
    CantShoot,
    InvalidTeam,
    PlayerDoesNotExist,
    RespawnFull,
)
from .handlers import CreaturesHandler, ShootsHandler, ShootTrajectory
from .logger import logger
from .mapa import Mapa
from .score import Score


class GameHandler:

    INVALID_UID_PLAYER = -1

    def __init__(self, server: "BaseServerHandler"):
        self.pw_map = Mapa("mapa")
        self.score = Score()
        self.ch = CreaturesHandler()
        self.sh = ShootsHandler(self.ch, self._hit_callback, self._die_callback)
        self.ch.pw_map = self.pw_map  # TODO: move as CreaturesHandler argument
        self.ch.score = self.score
        self.peers: dict[tuple[str, int], int] = {}
        self.server = server
        self.bots: dict[int, dict[int, Bot]] = {Team.BLUE: {}, Team.RED: {}}

    def command_dispatcher(self, client: "BaseConnection", command: str, payload: dict):
        uid = self.peers.get(client.address, self.INVALID_UID_PLAYER)
        if command != Login.action and uid == self.INVALID_UID_PLAYER:
            # messages coming from a not yet logged in player, ignore them
            logger.warning(f"{client.address} sending {command}. Ignored.")
            return

        return getattr(self, command)(client, uid, **dict(payload))

    def broadcast(self, cmd: Command):
        self.server.broadcast(cmd)

    def login(self, client: "BaseConnection", uid: int,team: int) -> int:
        """
        Generate the player object and add it to the peer list.
        INVALID_UID_PLAYER is used as uid the first time,
        then replaced by the proper player id if login went successful.
        """
        try:
            # create player
            player, other_players, score, pw_map = create_player(team, self.ch)
            uid = player.uid
        except RespawnFull:
            client.send_message(ServerError(description=RespawnFull.details))
        except InvalidTeam:
            client.send_message(ServerError(description=InvalidTeam.details))
        else:
            # map
            client.send_message(SendMap(sec_map=pw_map.array_map))
            # create new player on all the clients
            self.broadcast(CreateObject(obj_data=player.get_data()))
            # let the client know who he is
            client.send_message(YourID(id=player.uid))
            # create all the players on the new client
            client.send_message(CreateObjects(objs_data=[p.get_data() for p in other_players]))
            # update the score
            client.send_message(UpdateScore(blue=score[0], red=score[1]))

        # associate ip/port with uid, for the logout case
        self.peers[client.address] = uid

        return uid

    def move(self, client: "BaseConnection", uid: int, direction: str) -> bool:
        try:
            jug = move_player(uid, direction, self.ch)
        except (BlockedPosition, CantMove, PlayerDoesNotExist):
            return False
        else:
            self.broadcast(MoveObject(uid=uid, x=jug.x, y=jug.y))

        return True

    def shoot(self, client: "BaseConnection", uid: int, direction: str) -> bool:
        try:
            bh: ShootTrajectory = shoot_action(uid, direction, self.sh)
        except (CantShoot, PlayerDoesNotExist):
            return False
        else:
            self.broadcast(PlayerShoot(uid=uid, direction=direction, x=bh.bala.x, y=bh.bala.y))

        return True

    def restart_round(self) -> bool:
        """
        Restart the round.
        """
        try:
            players, new_score = restart_round(self.ch)
        except PlayerDoesNotExist:
            return False
        else:
            self.broadcast(UpdateScore(blue=new_score[0], red=new_score[1]))
            for p in players:
                self.broadcast(MoveObject(uid=p.uid, x=p.x, y=p.y))
                self.broadcast(PlayerRevive(uid=p.uid))

        logger.info("[RestartRound] Round restarted.")
        return True

    def _hit_callback(self, uid: int, damage: int) -> bool:
        """
        Callback when a player get hitted: substract life.
        """
        self.broadcast(PlayerHit(uid=uid, dmg=damage))

        return True

    def _die_callback(self, uid: int) -> bool:
        """
        Callback when a player die: revive it and update score.
        """
        score = increase_score(uid, self.ch)
        player = revive_player(uid, self.ch)
        self.broadcast(PlayerRevive(uid=uid))
        self.broadcast(MoveObject(uid=uid, x=player.x, y=player.y))
        self.broadcast(UpdateScore(blue=score[0], red=score[1]))
        logger.info(f"Score updated: Blue {score[0]} - Red {score[1]}")

        return True

    def logout(self, address: tuple[str, int]):
        uid = self.peers.pop(address)
        self.ch.del_creature_by_uid(uid)
        self.broadcast(PlayerLogout(uid=uid))

        return uid

    def add_bot(self, team: int) -> int:
        try:
            # create bot
            bot, _, _, _ = create_player(team, self.ch)
        except RespawnFull:
            logger.warning("[AddBot] Respawn Full. Try again later...")
            return self.INVALID_UID_PLAYER

        # let all player knows
        self.broadcast(CreateObject(obj_data=bot.get_data()))
        self.bots[team][bot.uid] = Bot(bot, self)
        logger.info(f"[AddBot] Bot for color {team} added.")

        return bot.uid

    def remove_bot(self, team: int) -> int:
        if not len(self.bots[team]):
            logger.info(f"[RemoveBot] No bots for color {team} found. Ignoring.")
            return self.INVALID_UID_PLAYER

        uid , bot = self.bots[team].popitem()
        bot.online = False
        self.ch.del_creature_by_uid(uid)
        self.broadcast(PlayerLogout(uid=uid))
        logger.info(f"[RemoveBot] Bot for color {team} removed.")

        return uid

    def remove_all_bots(self) -> bool:
        for t in Team.BLUE, Team.RED:
            # TODO: walrus operator?
            for uid, bot in self.bots[t].items():
                bot.online = False
                self.ch.del_creature_by_uid(uid)
                self.broadcast(PlayerLogout(uid=uid))
            self.bots[t] = {}

        logger.info("[RemoveAllBots] All bots removed.")
        return True
