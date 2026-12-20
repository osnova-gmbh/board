"""One GitHub REST data set shared between isolated Board imports."""
import threading


class GitHub:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}
        self.serial = 0
        self.read_only = False
        self.race = None

    def __call__(self, args):
        patch = args[0] == "-X"
        path = args[2] if patch else args[0]
        with self.lock:
            if len(args) == 1:
                resource, query = path.split("?")
                offset = 100 * (int(query.split("=")[-1]) - 1)
                result = [dict(r) for r in self.rows.get(resource, [])[offset:offset + 100]]
                race = self.race if not result else None
            elif self.read_only:
                return None
            else:
                fields = dict(arg.split("=", 1) for arg in args if "=" in arg)
                if patch:
                    ident = int(path.split("/")[-1])
                    row = next(r for rows in self.rows.values() for r in rows if r["id"] == ident)
                    row.update(fields)
                    return dict(row)
                self.serial += 1
                row = {"id": self.serial, **fields}
                if "/statuses/" in path:
                    repo, sha = path.split("/statuses/")
                    self.rows.setdefault(f"{repo}/commits/{sha}/statuses", []).insert(0, row)
                else:
                    self.rows.setdefault(path, []).append(row)
                return dict(row)
        if race:
            race.wait(timeout=10)
        return result


def install():
    from board import claims
    claims.api = GitHub()
