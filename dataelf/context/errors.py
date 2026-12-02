class ArchiveError(ValueError):
    def __init__(self, code, message):
        self.code=code
        super().__init__(f'{code}: {message}')
